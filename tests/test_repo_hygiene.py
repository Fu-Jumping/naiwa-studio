from __future__ import annotations

import hashlib
import json
import re
import subprocess
import unittest
import urllib.parse
from pathlib import Path

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
PRESETS_DIR = REPO_ROOT / "presets"
ASSETS_DIR = REPO_ROOT / "assets"
LOCAL_DIR = REPO_ROOT / "_local"
PHOSPHOR_CSS = REPO_ROOT / "app" / "web" / "vendor" / "phosphor" / "regular" / "style.css"

MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\r\n]+)\)")
MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)\r\n]+)\)")
MD_REF_RE = re.compile(r"^\s*\[[^\]]+\]:\s*(\S+)", re.MULTILINE)
HTML_ATTR_RE = re.compile(r"<(?:img|a)\b[^>]*?\b(?:src|href)\s*=\s*([\"'])(.*?)\1", re.IGNORECASE | re.DOTALL)
HTML_IMG_SRC_RE = re.compile(r"<img\b[^>]*?\bsrc\s*=\s*([\"'])(.*?)\1", re.IGNORECASE | re.DOTALL)

# SHA-256 prefix digests of disallowed third-party platform / legacy scraped terms
# (stored as one-way hashes so zero disallowed terms ever appear verbatim in tracked files)
DISALLOWED_TERM_LENGTHS = (2, 3, 4, 7, 10, 11, 12, 15)
DISALLOWED_TERM_DIGESTS = frozenset(
    {
        "1a97b6b3ac07d5af",
        "1f846f1102c2d894",
        "29acea04dd4c12bf",
        "35b98ce2c0fd7438",
        "4727ec18cb0dbf03",
        "4e0633a4940a2c17",
        "54d247ad78d3d327",
        "56d71f37b1233688",
        "5aeb47c876d06d2d",
        "6c0831b2211ac482",
        "84061a54475354e0",
        "88c99e86b9f79fbc",
        "89065b73a7fcd9c7",
        "8a1924daf5f9c0c8",
        "8d9c5cf53e308dc1",
        "b922c8ea28e24f33",
        "d26c6a08a591011a",
        "fc1dba5f8f246d49",
    }
)


def _has_disallowed_term(text: str) -> str | None:
    low = text.lower()
    n = len(low)
    for size in DISALLOWED_TERM_LENGTHS:
        if n < size:
            continue
        for i in range(0, n - size + 1):
            chunk = low[i : i + size]
            digest = hashlib.sha256(chunk.encode("utf-8")).hexdigest()[:16]
            if digest in DISALLOWED_TERM_DIGESTS:
                # For 3-char ASCII token, ensure word boundary so normal substrings don't false-match
                if size == 3 and chunk.isascii():
                    prev_ok = i == 0 or not low[i - 1].isalnum()
                    next_ok = (i + size) == n or not low[i + size].isalnum()
                    if not (prev_ok and next_ok):
                        continue
                return digest
    return None


def _run_git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _clean_link_target(raw: str) -> str:
    target = raw.strip()
    if target.startswith("<") and ">" in target:
        target = target[1 : target.index(">")].strip()
    else:
        title_match = re.match(r'^(\S+?)\s+(?:"[^"]*"|\'[^\']*\')\s*$', target)
        if title_match:
            target = title_match.group(1)
    return target.split("#", 1)[0].split("?", 1)[0].strip()


def _iter_repo_files() -> list[Path]:
    ignored_roots = {
        ".git",
        "_local",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        "build",
        "dist",
        ".venv",
        "venv",
        ".idea",
        ".vscode",
    }

    def _is_skipped(rel_parts: tuple[str, ...]) -> bool:
        return any(part in ignored_roots or part.startswith(".env") for part in rel_parts)

    res = subprocess.run(
        ["git", "ls-files", "-z", "-co", "--exclude-standard"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=False,
    )
    if res.returncode == 0:
        files: list[Path] = []
        seen: set[Path] = set()
        for raw_rel in res.stdout.split(b"\x00"):
            if not raw_rel:
                continue
            rel_str = raw_rel.decode("utf-8", errors="surrogateescape")
            p = REPO_ROOT / rel_str
            if not p.is_file():
                continue
            try:
                rel_parts = p.relative_to(REPO_ROOT).parts
            except ValueError:
                continue
            if _is_skipped(rel_parts):
                continue
            if p not in seen:
                seen.add(p)
                files.append(p)
        return sorted(files)

    files = []
    for path in REPO_ROOT.rglob("*"):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(REPO_ROOT).parts
        if _is_skipped(rel_parts):
            continue
        files.append(path)
    return sorted(files)


def _extract_readme_images(md_text: str) -> list[str]:
    targets = [_clean_link_target(m.group(1)) for m in MD_IMAGE_RE.finditer(md_text)]
    targets.extend(_clean_link_target(m.group(2)) for m in HTML_IMG_SRC_RE.finditer(md_text))
    return [t for t in targets if t]


class TestRepoHygiene(unittest.TestCase):
    def test_git_initialized_and_local_strictly_ignored(self) -> None:
        self.assertTrue((REPO_ROOT / ".git").is_dir())
        gitignore_text = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("_local", gitignore_text)
        self.assertIn(".env", gitignore_text)

        for probe in ("_local/", "_local/studio_data/sessions.json", ".env"):
            res = _run_git("check-ignore", "-q", probe)
            self.assertEqual(res.returncode, 0, f"Expected git check-ignore to match '{probe}'")

        status = _run_git("status", "--porcelain")
        self.assertEqual(status.returncode, 0)
        for line in status.stdout.splitlines():
            if len(line) < 4:
                continue
            path_part = line[3:].strip().strip('"').replace("\\", "/")
            if " -> " in path_part:
                path_part = path_part.split(" -> ")[-1].strip('"')
            self.assertFalse(path_part == "_local" or path_part.startswith("_local/"), f"_local leaked: {line}")

        ls_local = _run_git("ls-files", "_local")
        self.assertEqual(ls_local.stdout.strip(), "", f"_local has tracked files: {ls_local.stdout}")

    def test_zero_forbidden_scraped_references_in_tracked_files_and_history(self) -> None:
        binary_exts = {
            ".png", ".jpg", ".jpeg", ".webp",
            ".woff2", ".woff", ".ttf", ".ico", ".svg", ".zip",
            ".pyc", ".exe", ".dll",
        }
        forbidden_png_keys = {"prompt", "workflow", "parameters", "comment"}
        allowed_jpeg_keys = {
            "jfif", "jfif_version", "dpi", "jfif_unit", "jfif_density",
            "adobe", "adobe_transform", "progressive",
        }
        assets_resolved = ASSETS_DIR.resolve()
        styles_assets_resolved = (ASSETS_DIR / "styles").resolve()

        for p in _iter_repo_files():
            rel = p.relative_to(REPO_ROOT).as_posix()
            # Scan every tracked filename/path (including binary images)
            self.assertIsNone(_has_disallowed_term(rel), f"Disallowed filename/path detected: {rel}")
            ext = p.suffix.lower()
            if ext in binary_exts:
                resolved_p = p.resolve()
                # Verify public PNG assets contain zero internal generation metadata
                if ext == ".png" and resolved_p.is_relative_to(assets_resolved):
                    with Image.open(p) as im:
                        info_lower = {str(k).lower() for k in im.info}
                        bad_keys = info_lower & forbidden_png_keys
                        self.assertEqual(bad_keys, set(), f"Unstripped PNG metadata {bad_keys} in {rel}")
                # Verify style board JPEGs carry only clean encoder allowlist info (no EXIF/XMP/comment/prompt)
                elif ext in (".jpg", ".jpeg") and resolved_p.is_relative_to(styles_assets_resolved):
                    with Image.open(p) as im:
                        info_lower = {str(k).lower() for k in im.info}
                        unexpected = info_lower - allowed_jpeg_keys
                        self.assertEqual(unexpected, set(), f"Unexpected JPEG metadata {unexpected} in {rel}")
                continue
            text = p.read_text(encoding="utf-8", errors="ignore")
            hit = _has_disallowed_term(text)
            self.assertIsNone(hit, f"Disallowed legacy/platform term (digest={hit}) found in {rel}")

        log_res = _run_git("log", "--all", "--format=%B")
        if log_res.returncode == 0 and log_res.stdout.strip():
            log_hit = _has_disallowed_term(log_res.stdout)
            self.assertIsNone(log_hit, f"Disallowed term (digest={log_hit}) found in git commit history")

    def test_no_tracked_markdown_links_into_local(self) -> None:
        md_files = [p for p in _iter_repo_files() if p.suffix.lower() == ".md"]
        self.assertGreater(len(md_files), 0)
        local_resolved = LOCAL_DIR.resolve()
        for md_path in md_files:
            text = md_path.read_text(encoding="utf-8")
            raw_targets = [_clean_link_target(m.group(1)) for m in MD_LINK_RE.finditer(text)]
            raw_targets.extend(_clean_link_target(m.group(1)) for m in MD_REF_RE.finditer(text))
            raw_targets.extend(_clean_link_target(m.group(2)) for m in HTML_ATTR_RE.finditer(text))
            for target in raw_targets:
                if not target or target.startswith("#") or target.lower().startswith(("http://", "https://", "mailto:")):
                    continue
                decoded = urllib.parse.unquote(target)
                normalized = decoded.replace("\\", "/")
                self.assertIsNone(re.search(r"(^|/)_local(/|$)", normalized), f"{md_path} links to _local/: {target}")
                resolved = (md_path.parent / decoded).resolve()
                self.assertFalse(resolved == local_resolved or resolved.is_relative_to(local_resolved))

    def test_v2_presets_and_public_assets_integrity(self) -> None:
        variants_data = json.loads((PRESETS_DIR / "variants.json").read_text(encoding="utf-8"))
        styles_data = json.loads((PRESETS_DIR / "styles.json").read_text(encoding="utf-8"))
        scenes_data = json.loads((PRESETS_DIR / "scenes.json").read_text(encoding="utf-8"))
        actions_data = json.loads((PRESETS_DIR / "actions.json").read_text(encoding="utf-8"))
        params_data = json.loads((PRESETS_DIR / "params.json").read_text(encoding="utf-8"))

        for name, data in (
            ("variants.json", variants_data),
            ("styles.json", styles_data),
            ("scenes.json", scenes_data),
            ("actions.json", actions_data),
            ("params.json", params_data),
        ):
            self.assertEqual(data.get("schema_version"), "2.0", f"{name} must be schema_version 2.0")

        # Parse bundled Phosphor Regular CSS classes so every preset icon renders reliably offline
        self.assertTrue(PHOSPHOR_CSS.is_file(), f"Missing Phosphor CSS: {PHOSPHOR_CSS}")
        phosphor_css_text = PHOSPHOR_CSS.read_text(encoding="utf-8")
        phosphor_icons = set(re.findall(r"\.ph\.(ph-[a-z0-9-]+):before", phosphor_css_text))
        self.assertGreater(len(phosphor_icons), 100)

        # 18 original desensitized styles with 4 yieldable slots, clean 864x1152 boards, and valid sample_image
        styles = styles_data["styles"]
        self.assertEqual(len(styles), 18)
        style_ids = {s["id"] for s in styles}
        cat_counts: dict[str, int] = {"photo": 0, "painting": 0, "print": 0, "craft": 0}
        for s in styles:
            self.assertIn(s["category"], cat_counts)
            cat_counts[s["category"]] += 1
            for slot in ("lighting", "palette", "texture", "composition"):
                self.assertTrue(str(s["slots"].get(slot, "")).strip())
            bp = (REPO_ROOT / s["board_path"]).resolve()
            self.assertTrue(bp.is_file(), f"Missing style board: {bp}")
            with Image.open(bp) as im:
                im.verify()
            sample_rel = str(s.get("sample_image") or "").strip()
            self.assertTrue(sample_rel, f"Style {s['id']} missing sample_image")
            sp = (REPO_ROOT / sample_rel).resolve()
            self.assertTrue(sp.is_file(), f"Missing sample_image for {s['id']}: {sp}")
            with Image.open(sp) as sim:
                sim.verify()
        self.assertEqual(cat_counts, {"photo": 6, "painting": 4, "print": 4, "craft": 4})

        # 8 core characters with clean PNG sheet + square front thumb + valid default_style
        variants = variants_data["variants"]
        self.assertEqual(len(variants), 8)
        variant_ids = {v["id"] for v in variants}
        self.assertEqual(variant_ids, {"naiwa", "xiaonaiwa", "naidan", "naishu", "naidou", "naigou", "naimao", "naifen"})
        for v in variants:
            self.assertIn(v["anatomy"], {"biped", "quadruped", "armless"})
            self.assertIn(v.get("default_style"), style_ids, f"Invalid default_style on variant {v['id']}")
            for img_field in ("sheet_path", "thumb_path", "sample_image"):
                p = (REPO_ROOT / v[img_field]).resolve()
                self.assertTrue(p.is_file(), f"Missing {img_field} for {v['id']}: {p}")
                with Image.open(p) as im:
                    im.verify()

        # Style-scoped scenes: first is "free", 46 total (>= 2 per style), zero char_id coupling, valid icons
        scenes = scenes_data["scenes"]
        self.assertEqual(scenes[0]["id"], "free")
        self.assertGreaterEqual(len(scenes), 46)
        self.assertIn(scenes[0].get("icon"), phosphor_icons, "Invalid Phosphor icon on free scene")
        scene_ids = {sc["id"] for sc in scenes}
        scenes_per_style: dict[str, int] = {sid: 0 for sid in style_ids}
        for sc in scenes[1:]:
            self.assertIn(sc.get("style_id"), style_ids, f"Scene {sc.get('id')} references invalid style_id")
            self.assertNotIn("char_id", sc, f"Style-scoped scene {sc.get('id')} must not hard-bind a character")
            self.assertTrue(str(sc.get("text") or "").strip())
            self.assertIn(sc.get("icon"), phosphor_icons, f"Invalid Phosphor icon on scene {sc.get('id')}: {sc.get('icon')}")
            scenes_per_style[sc["style_id"]] += 1
        for sid, cnt in scenes_per_style.items():
            self.assertGreaterEqual(cnt, 2, f"Style {sid} should provide at least 2 exclusive scenes")

        # Independent orthogonal action presets: first is "none", >= 20 total, zero style/char coupling, valid icons
        actions = actions_data["actions"]
        self.assertEqual(actions[0]["id"], "none")
        self.assertGreaterEqual(len(actions), 20)
        self.assertIn(actions[0].get("icon"), phosphor_icons, "Invalid Phosphor icon on none action")
        hand_action_markers = ("手", "拿", "举", "捧", "握", "端", "撑", "拎", "抱", "指", "捂", "筷", "锅", "放大镜", "垂钓")
        for act in actions[1:]:
            act_text = str(act.get("text") or "").strip()
            self.assertTrue(str(act.get("label") or "").strip())
            self.assertTrue(act_text)
            self.assertNotIn("style_id", act)
            self.assertNotIn("char_id", act)
            self.assertIn(act.get("icon"), phosphor_icons, f"Invalid Phosphor icon on action {act.get('id')}: {act.get('icon')}")
            if any(tok in act_text for tok in hand_action_markers):
                self.assertTrue(
                    str(act.get("armless_text") or "").strip(),
                    f"Hand-verb action {act.get('id')} must define armless_text",
                )
                self.assertTrue(
                    str(act.get("quadruped_text") or "").strip(),
                    f"Hand-verb action {act.get('id')} must define quadruped_text",
                )

        # 8 numeric aspect ratios & 1/2/4 generation counts & valid defaults
        ratios = {r["id"] for r in params_data["aspect_ratios"]}
        self.assertEqual(ratios, {"1:1", "3:4", "4:3", "2:3", "3:2", "9:16", "16:9", "21:9"})
        self.assertEqual(params_data["generation_counts"], [1, 2, 4])
        self.assertIn(params_data["defaults"]["char_id"], variant_ids)
        self.assertIn(params_data["defaults"]["style_id"], style_ids)
        self.assertIn(params_data["defaults"]["scene_id"], scene_ids)
        self.assertIn(params_data["defaults"]["action_id"], {a["id"] for a in actions})

    def test_readmes_embed_only_valid_assets_images(self) -> None:
        import xml.etree.ElementTree as ET

        assets_resolved = ASSETS_DIR.resolve()
        for readme_name in ("README.md", "README.en.md"):
            readme_path = REPO_ROOT / readme_name
            self.assertTrue(readme_path.is_file())
            content = readme_path.read_text(encoding="utf-8").strip()
            targets = _extract_readme_images(content)
            self.assertGreaterEqual(len(targets), 1)
            for target in targets:
                self.assertFalse(target.lower().startswith(("http://", "https://", "data:")))
                resolved = (readme_path.parent / target).resolve()
                self.assertTrue(resolved.is_relative_to(assets_resolved), f"{readme_name} image outside assets/: {target}")
                self.assertTrue(resolved.is_file(), f"{readme_name} missing image: {resolved}")
                if resolved.suffix.lower() == ".svg":
                    svg_text = resolved.read_text(encoding="utf-8")
                    self.assertNotIn("<script", svg_text.lower(), f"Unsafe script tag in SVG: {target}")
                    root = ET.fromstring(svg_text)
                    self.assertTrue(root.tag.lower().endswith("svg"), f"Invalid SVG root in {target}: {root.tag}")
                else:
                    with Image.open(resolved) as im:
                        im.verify()

    def test_commit_convention_and_collaboration_skill(self) -> None:
        for doc in (REPO_ROOT / "COMMIT_CONVENTION.md", REPO_ROOT / ".agents" / "skills" / "nawa-collab" / "SKILL.md"):
            self.assertTrue(doc.is_file())
            text = doc.read_text(encoding="utf-8")
            for kw in ("feat", "fix", "docs"):
                self.assertIn(kw, text)


if __name__ == "__main__":
    unittest.main()
