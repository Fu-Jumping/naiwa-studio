from __future__ import annotations

import hashlib
import json
import re
import subprocess
import unicodedata
import unittest
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
PRESETS_DIR = REPO_ROOT / "presets"
ASSETS_DIR = REPO_ROOT / "assets"
LOCAL_DIR = REPO_ROOT / "_local"
PHOSPHOR_CSS = REPO_ROOT / "app" / "web" / "vendor" / "phosphor" / "regular" / "style.css"

MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(((?:[^()\r\n]|\([^()\r\n]*\))+)\)")
MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(((?:[^()\r\n]|\([^()\r\n]*\))+)\)")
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


_SAFE_CHUNK_CACHE: set[str] = set()
_DISALLOWED_CHUNK_CACHE: dict[str, str] = {}


def _has_disallowed_term(text: str) -> str | None:
    low = text.lower()
    n = len(low)
    for size in DISALLOWED_TERM_LENGTHS:
        if n < size:
            continue
        for i in range(0, n - size + 1):
            chunk = low[i : i + size]
            if chunk in _SAFE_CHUNK_CACHE:
                continue
            digest = _DISALLOWED_CHUNK_CACHE.get(chunk)
            if digest is None:
                cand = hashlib.sha256(chunk.encode("utf-8")).hexdigest()[:16]
                if cand in DISALLOWED_TERM_DIGESTS:
                    _DISALLOWED_CHUNK_CACHE[chunk] = cand
                    digest = cand
                else:
                    if len(_SAFE_CHUNK_CACHE) < 250_000:
                        _SAFE_CHUNK_CACHE.add(chunk)
                    continue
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


def _is_skipped_repo_path(rel_parts: tuple[str, ...], *, is_tracked: bool = False) -> bool:
    root_only_ignored = {
        ".git",
        "_local",
        "node_modules",
        "build",
        "dist",
        ".venv",
        "venv",
        ".idea",
        ".vscode",
    }
    nested_ignored = {
        "__pycache__",
        ".pytest_cache",
    }
    if not rel_parts:
        return False
    if not is_tracked and rel_parts[0] in root_only_ignored:
        return True
    for part in rel_parts:
        if part in nested_ignored:
            return True
        if part in (".env", ".env.local") or (part.startswith(".env.") and part.endswith(".local")):
            return True
    return False


def _iter_repo_files() -> list[Path]:
    tracked_res = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=False,
    )
    untracked_res = subprocess.run(
        ["git", "ls-files", "-z", "-o", "--exclude-standard"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=False,
    )
    if tracked_res.returncode == 0 and untracked_res.returncode == 0:
        files: list[Path] = []
        seen: set[Path] = set()
        for raw_out, is_tracked in ((tracked_res.stdout, True), (untracked_res.stdout, False)):
            for raw_rel in raw_out.split(b"\x00"):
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
                if _is_skipped_repo_path(rel_parts, is_tracked=is_tracked):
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
        if _is_skipped_repo_path(rel_parts, is_tracked=False):
            continue
        files.append(path)
    return sorted(files)


_FENCE_OPEN_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")


def _strip_heading_inline_markdown(heading: str) -> str:
    s = re.sub(r"\s+#+\s*$", "", heading)
    s = re.sub(r"!\[([^\]]*)\]\((?:[^()\r\n]|\([^()\r\n]*\))+\)", r"\1", s)
    s = re.sub(r"\[([^\]]*)\]\((?:[^()\r\n]|\([^()\r\n]*\))+\)", r"\1", s)
    s = re.sub(r"`([^`]*)`", r"\1", s)
    return s


def _github_heading_slug(heading: str) -> str:
    s = heading.strip().lower()
    out: list[str] = []
    for ch in s:
        cat = unicodedata.category(ch)
        if ch in (" ", "-", "_"):
            out.append("-" if ch == " " else ch)
        elif cat[0] in ("L", "N"):
            out.append(ch)
    return "".join(out)


def _collect_heading_slugs(md_text: str) -> set[str]:
    slugs: set[str] = set()
    counts: dict[str, int] = {}
    fence_char: str | None = None
    fence_len = 0
    for line in md_text.splitlines():
        if fence_char is not None:
            if re.match(rf"^[ \t]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$", line):
                fence_char = None
                fence_len = 0
            continue
        m_open = _FENCE_OPEN_RE.match(line)
        if m_open:
            marker, info = m_open.group(1), m_open.group(2)
            if not (marker[0] == "`" and "`" in info):
                fence_char = marker[0]
                fence_len = len(marker)
                continue
        m = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
        if not m:
            continue
        base = _github_heading_slug(_strip_heading_inline_markdown(m.group(2)))
        idx = counts.get(base, 0)
        counts[base] = idx + 1
        slugs.add(base if idx == 0 else f"{base}-{idx}")
    return slugs


def _strip_fenced_code(md_text: str) -> str:
    out: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for line in md_text.splitlines(keepends=True):
        stripped_nl = line.rstrip("\r\n")
        if fence_char is not None:
            if re.match(rf"^[ \t]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$", stripped_nl):
                fence_char = None
                fence_len = 0
            continue
        m_open = _FENCE_OPEN_RE.match(stripped_nl)
        if m_open:
            marker, info = m_open.group(1), m_open.group(2)
            if not (marker[0] == "`" and "`" in info):
                fence_char = marker[0]
                fence_len = len(marker)
                continue
        out.append(line)
    return "".join(out)


def _extract_readme_images(md_text: str) -> list[str]:
    targets = [_clean_link_target(m.group(1)) for m in MD_IMAGE_RE.finditer(md_text)]
    targets.extend(_clean_link_target(m.group(2)) for m in HTML_IMG_SRC_RE.finditer(md_text))
    return [t for t in targets if t]


class TestRepoHygiene(unittest.TestCase):
    def test_git_initialized_and_local_strictly_ignored(self) -> None:
        git_entry = REPO_ROOT / ".git"
        self.assertTrue(
            git_entry.is_dir() or git_entry.is_file(),
            "Expected .git directory or git worktree file",
        )
        wt_res = _run_git("rev-parse", "--is-inside-work-tree")
        self.assertEqual(wt_res.returncode, 0)
        self.assertEqual(wt_res.stdout.strip(), "true")
        gitignore_text = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("_local", gitignore_text)
        self.assertIn(".env", gitignore_text)

        for probe in ("_local/", "_local/studio_data/sessions.json", ".env"):
            res = _run_git("check-ignore", "-q", probe)
            self.assertEqual(res.returncode, 0, f"Expected git check-ignore to match '{probe}'")

        status = subprocess.run(
            ["git", "status", "--porcelain=v1", "-z", "-uall"],
            cwd=REPO_ROOT,
            capture_output=True,
            check=False,
        )
        self.assertEqual(status.returncode, 0)
        tokens = status.stdout.split(b"\x00")
        idx = 0
        while idx < len(tokens):
            rec = tokens[idx]
            idx += 1
            if not rec or len(rec) < 4:
                continue
            xy = rec[:2].decode("ascii", errors="replace")
            path_part = rec[3:].decode("utf-8", errors="surrogateescape").replace("\\", "/")
            paths_to_check = [path_part]
            if ("R" in xy or "C" in xy) and idx < len(tokens):
                orig_part = tokens[idx].decode("utf-8", errors="surrogateescape").replace("\\", "/")
                idx += 1
                paths_to_check.append(orig_part)
            for p_norm in paths_to_check:
                self.assertFalse(p_norm == "_local" or p_norm.startswith("_local/"), f"_local leaked: {xy} {p_norm}")

        ls_local = _run_git("ls-files", "_local")
        self.assertEqual(ls_local.stdout.strip(), "", f"_local has tracked files: {ls_local.stdout}")

    def test_zero_forbidden_scraped_references_in_tracked_files_and_history(self) -> None:
        binary_exts = {
            ".png", ".jpg", ".jpeg", ".webp", ".gif", ".avif", ".svgz",
            ".mp4", ".webm",
            ".woff2", ".woff", ".ttf", ".ico", ".zip",
            ".pyc", ".exe", ".dll",
        }
        forbidden_png_keys = {
            "prompt", "workflow", "parameters", "comment",
            "description", "software", "author", "artist",
            "xml:com.adobe.xmp", "exif", "source", "title",
            "copyright", "raw profile type exif",
        }
        allowed_jpeg_keys = {
            "jfif", "jfif_version", "dpi", "jfif_unit", "jfif_density",
            "adobe", "adobe_transform", "progressive",
        }
        assets_resolved = ASSETS_DIR.resolve()

        for p in _iter_repo_files():
            rel = p.relative_to(REPO_ROOT).as_posix()
            # Scan every tracked filename/path (including binary images)
            self.assertIsNone(_has_disallowed_term(rel), f"Disallowed filename/path detected: {rel}")
            ext = p.suffix.lower()
            if ext in binary_exts:
                resolved_p = p.resolve()
                # Verify public PNG assets contain zero internal generation or authoring metadata
                if ext == ".png" and resolved_p.is_relative_to(assets_resolved):
                    with Image.open(p) as im:
                        info_lower = {str(k).lower() for k in im.info}
                        bad_keys = info_lower & forbidden_png_keys
                        self.assertEqual(bad_keys, set(), f"Unstripped PNG metadata {bad_keys} in {rel}")
                # Verify all public JPEGs carry only clean encoder allowlist info (no EXIF/XMP/comment/prompt)
                elif ext in (".jpg", ".jpeg") and resolved_p.is_relative_to(assets_resolved):
                    with Image.open(p) as im:
                        info_lower = {str(k).lower() for k in im.info}
                        unexpected = info_lower - allowed_jpeg_keys
                        self.assertEqual(unexpected, set(), f"Unexpected JPEG metadata {unexpected} in {rel}")
                continue
            text = p.read_text(encoding="utf-8", errors="ignore")
            if ext == ".svg" and p.resolve().is_relative_to(assets_resolved):
                self.assertNotIn("<script", text.lower(), f"Unsafe script tag in SVG: {rel}")
                root = ET.fromstring(text)
                self.assertTrue(root.tag.lower().endswith("svg"), f"Invalid SVG root in {rel}: {root.tag}")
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

    def test_markdown_links_and_anchors_resolve(self) -> None:
        md_files = [p for p in _iter_repo_files() if p.suffix.lower() == ".md"]
        slugs_by_file = {
            p.resolve(): _collect_heading_slugs(p.read_text(encoding="utf-8"))
            for p in md_files
        }
        for md_path in md_files:
            text = _strip_fenced_code(md_path.read_text(encoding="utf-8"))
            raw_targets = [m.group(1) for m in MD_LINK_RE.finditer(text)]
            raw_targets.extend(m.group(1) for m in MD_REF_RE.finditer(text))
            raw_targets.extend(m.group(2) for m in HTML_ATTR_RE.finditer(text))
            for raw in raw_targets:
                target = raw.strip()
                if not target or target.lower().startswith(("http://", "https://", "mailto:", "data:")):
                    continue
                if target.startswith("<") and ">" in target:
                    target = target[1 : target.index(">")].strip()
                else:
                    title_match = re.match(r'^(\S+?)\s+(?:"[^"]*"|\'[^\']*\')\s*$', target)
                    if title_match:
                        target = title_match.group(1)
                if "#" in target:
                    path_part, anchor = target.split("#", 1)
                else:
                    path_part, anchor = target, ""
                path_part = path_part.split("?", 1)[0].strip()
                target_file = md_path.resolve() if not path_part else (md_path.parent / urllib.parse.unquote(path_part)).resolve()
                self.assertTrue(target_file.exists(), f"Broken link in {md_path}: {raw} -> {target_file}")
                if anchor and target_file in slugs_by_file:
                    decoded_anchor = urllib.parse.unquote(anchor)
                    self.assertIn(decoded_anchor, slugs_by_file[target_file], f"Broken anchor in {md_path}: {raw}")

    def test_v2_presets_and_public_assets_integrity(self) -> None:
        variants_data = json.loads((PRESETS_DIR / "variants.json").read_text(encoding="utf-8"))
        styles_data = json.loads((PRESETS_DIR / "styles.json").read_text(encoding="utf-8"))
        scenes_data = json.loads((PRESETS_DIR / "scenes.json").read_text(encoding="utf-8"))
        actions_data = json.loads((PRESETS_DIR / "actions.json").read_text(encoding="utf-8"))
        outfits_data = json.loads((PRESETS_DIR / "outfits.json").read_text(encoding="utf-8"))
        params_data = json.loads((PRESETS_DIR / "params.json").read_text(encoding="utf-8"))

        for name, data in (
            ("variants.json", variants_data),
            ("styles.json", styles_data),
            ("scenes.json", scenes_data),
            ("actions.json", actions_data),
            ("outfits.json", outfits_data),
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
        style_id_list = [s["id"] for s in styles]
        self.assertEqual(len(style_id_list), len(set(style_id_list)), "Duplicate style IDs")
        style_ids = set(style_id_list)
        cat_counts: dict[str, int] = {"photo": 0, "painting": 0, "print": 0, "craft": 0}
        for s in styles:
            self.assertIn(s["category"], cat_counts)
            cat_counts[s["category"]] += 1
            for slot in ("lighting", "palette", "texture", "composition"):
                self.assertTrue(str(s["slots"].get(slot, "")).strip())
            bp = (REPO_ROOT / s["board_path"]).resolve()
            self.assertTrue(bp.is_file(), f"Missing style board: {bp}")
            with Image.open(bp) as im:
                self.assertEqual(im.size, (864, 1152), f"Style board {s['id']} must be 864x1152, got {im.size}")
                im.verify()
            sample_rel = str(s.get("sample_image") or "").strip()
            self.assertTrue(sample_rel, f"Style {s['id']} missing sample_image")
            sp = (REPO_ROOT / sample_rel).resolve()
            self.assertTrue(sp.is_file(), f"Missing sample_image for {s['id']}: {sp}")
            with Image.open(sp) as sim:
                sim.verify()
        self.assertEqual(cat_counts, {"photo": 6, "painting": 4, "print": 4, "craft": 4})

        # 8 core characters with clean PNG sheet + square front thumb + valid default_style + custom_template
        variants = variants_data["variants"]
        self.assertEqual(len(variants), 8)
        variant_id_list = [v["id"] for v in variants]
        self.assertEqual(len(variant_id_list), len(set(variant_id_list)), "Duplicate variant IDs")
        variant_ids = set(variant_id_list)
        self.assertEqual(variant_ids, {"naiwa", "xiaonaiwa", "naidan", "naishu", "naidou", "naigou", "naimao", "naifen"})
        for v in variants:
            self.assertIn(v["anatomy"], {"biped", "quadruped", "armless"})
            self.assertIn(v.get("default_style"), style_ids, f"Invalid default_style on variant {v['id']}")
            for img_field in ("sheet_path", "thumb_path", "sample_image"):
                p = (REPO_ROOT / v[img_field]).resolve()
                self.assertTrue(p.is_file(), f"Missing {img_field} for {v['id']}: {p}")
                with Image.open(p) as im:
                    im.verify()
        custom_tpl = variants_data.get("custom_template")
        self.assertIsInstance(custom_tpl, dict)
        self.assertTrue(str(custom_tpl.get("id") or "").strip())
        self.assertTrue(str(custom_tpl.get("prefix_zh") or "").strip())
        base_opts = custom_tpl.get("base_options") or []
        self.assertGreaterEqual(len(base_opts), 1)
        for bid in base_opts:
            self.assertIn(bid, variant_ids, f"custom_template base_option invalid: {bid}")
        tpl_pat = str(custom_tpl.get("sheet_prompt_pattern") or "")
        self.assertIn("{name}", tpl_pat)
        self.assertIn("{trait}", tpl_pat)

        # Style-scoped scenes: first is "free", 46 total (>= 2 per style), zero char_id coupling, valid icons
        scenes = scenes_data["scenes"]
        self.assertEqual(scenes[0]["id"], "free")
        self.assertGreaterEqual(len(scenes), 46)
        self.assertIn(scenes[0].get("icon"), phosphor_icons, "Invalid Phosphor icon on free scene")
        scene_id_list = [sc["id"] for sc in scenes]
        self.assertEqual(len(scene_id_list), len(set(scene_id_list)), "Duplicate scene IDs")
        scene_ids = set(scene_id_list)
        scenes_per_style: dict[str, int] = {sid: 0 for sid in style_ids}
        for sc in scenes[1:]:
            self.assertIn(sc.get("style_id"), style_ids, f"Scene {sc.get('id')} references invalid style_id")
            self.assertNotIn("char_id", sc, f"Style-scoped scene {sc.get('id')} must not hard-bind a character")
            self.assertTrue(str(sc.get("text") or "").strip())
            self.assertIn(sc.get("icon"), phosphor_icons, f"Invalid Phosphor icon on scene {sc.get('id')}: {sc.get('icon')}")
            scenes_per_style[sc["style_id"]] += 1
        for sid, cnt in scenes_per_style.items():
            self.assertGreaterEqual(cnt, 2, f"Style {sid} should provide at least 2 exclusive scenes")

        # Independent orthogonal action presets: first is "none", >= 12 total, zero style/char coupling, valid icons
        actions = actions_data["actions"]
        self.assertEqual(actions[0]["id"], "none")
        self.assertEqual(len(actions), 12)
        action_id_list = [a["id"] for a in actions]
        self.assertEqual(len(action_id_list), len(set(action_id_list)), "Duplicate action IDs")
        self.assertIn(actions[0].get("icon"), phosphor_icons, "Invalid Phosphor icon on none action")
        hand_action_markers = ("手", "拿", "举", "捧", "握", "端", "撑", "拎", "抱", "指", "捂", "叉腰")
        for act in actions[1:]:
            act_text = str(act.get("text") or "").strip()
            self.assertTrue(str(act.get("label") or "").strip())
            self.assertTrue(act_text)
            self.assertNotIn("style_id", act)
            self.assertNotIn("char_id", act)
            self.assertIn(act.get("hand_use"), {"none", "one", "two"})
            self.assertIn(act.get("icon"), phosphor_icons, f"Invalid Phosphor icon on action {act.get('id')}: {act.get('icon')}")
            if act.get("hand_use") != "none" or any(tok in act_text for tok in hand_action_markers):
                self.assertTrue(
                    str(act.get("armless_text") or "").strip(),
                    f"Hand-verb action {act.get('id')} must define armless_text",
                )
                self.assertTrue(
                    str(act.get("quadruped_text") or "").strip(),
                    f"Hand-verb action {act.get('id')} must define quadruped_text",
                )

        # Independent orthogonal outfit & prop presets: first is "none", 17 total, zero style/char coupling, valid icons
        outfits = outfits_data["outfits"]
        self.assertEqual(outfits[0]["id"], "none")
        self.assertEqual(len(outfits), 17)
        outfit_id_list = [o["id"] for o in outfits]
        self.assertEqual(len(outfit_id_list), len(set(outfit_id_list)), "Duplicate outfit IDs")
        self.assertIn(outfits[0].get("icon"), phosphor_icons, "Invalid Phosphor icon on none outfit")
        for of in outfits[1:]:
            of_text = str(of.get("text") or "").strip()
            self.assertTrue(str(of.get("label") or "").strip())
            self.assertTrue(of_text)
            self.assertNotIn("style_id", of)
            self.assertNotIn("char_id", of)
            self.assertIn(of.get("category"), {"wear", "prop"})
            self.assertIn(of.get("needs_hands"), {"none", "one", "two"})
            self.assertIn(of.get("icon"), phosphor_icons, f"Invalid Phosphor icon on outfit {of.get('id')}: {of.get('icon')}")
            if of.get("needs_hands") != "none":
                self.assertTrue(str(of.get("placed_text") or "").strip(), f"Hand prop {of.get('id')} must define placed_text")
                self.assertTrue(str(of.get("armless_text") or "").strip(), f"Hand prop {of.get('id')} must define armless_text")
                self.assertTrue(str(of.get("quadruped_text") or "").strip(), f"Hand prop {of.get('id')} must define quadruped_text")

        # 8 numeric aspect ratios (32-aligned), 1/2/4 counts, 10 caption_styles w/ valid icons & valid defaults
        ratio_list = params_data["aspect_ratios"]
        ratio_id_list = [r["id"] for r in ratio_list]
        self.assertEqual(len(ratio_id_list), len(set(ratio_id_list)), "Duplicate aspect_ratio IDs")
        ratios = set(ratio_id_list)
        self.assertEqual(ratios, {"1:1", "3:4", "4:3", "2:3", "3:2", "9:16", "16:9", "21:9"})
        for r in ratio_list:
            self.assertEqual(int(r["width"]) % 32, 0, f"Ratio {r['id']} width not 32-aligned")
            self.assertEqual(int(r["height"]) % 32, 0, f"Ratio {r['id']} height not 32-aligned")
        self.assertEqual(params_data["generation_counts"], [1, 2, 4])

        quality_ids = [q["id"] for q in params_data["quality_presets"]]
        self.assertEqual(len(quality_ids), len(set(quality_ids)), "Duplicate quality_preset IDs")
        channel_ids = [c["id"] for c in params_data["channels"]]
        self.assertEqual(len(channel_ids), len(set(channel_ids)), "Duplicate channel IDs")

        caption_styles = params_data["caption_styles"]
        self.assertEqual(len(caption_styles), 10)
        cap_id_list = [cs["id"] for cs in caption_styles]
        self.assertEqual(len(cap_id_list), len(set(cap_id_list)), "Duplicate caption_style IDs")
        for cs in caption_styles:
            self.assertIn(cs.get("mode"), {"none", "overlay", "frame"})
            self.assertIn(cs.get("icon"), phosphor_icons, f"Invalid Phosphor icon on caption_style {cs.get('id')}")

        creation_type_list = params_data.get("creation_types") or []
        ct_id_list = [ct["id"] for ct in creation_type_list]
        self.assertEqual(ct_id_list, ["scene", "sticker"])
        for ct in creation_type_list:
            self.assertIn(ct.get("icon"), phosphor_icons, f"Invalid Phosphor icon on creation_type {ct.get('id')}")
            self.assertIn(ct.get("default_ratio"), ratios)

        defaults = params_data["defaults"]
        self.assertIn(defaults["creation_type"], set(ct_id_list))
        self.assertIn(defaults["char_id"], variant_ids)
        self.assertIn(defaults["style_id"], style_ids)
        self.assertIn(defaults["scene_id"], scene_ids)
        self.assertIn(defaults["action_id"], set(action_id_list))
        self.assertIn(defaults["outfit_id"], set(outfit_id_list))
        self.assertNotIn("solid_bg", defaults)
        self.assertIn(defaults["ratio"], ratios)
        self.assertIn(defaults["gen_count"], params_data["generation_counts"])
        self.assertIn(defaults["quality"], set(quality_ids))
        self.assertIn(defaults["channel"], set(channel_ids))

    def test_readmes_embed_only_valid_assets_images(self) -> None:
        assets_resolved = ASSETS_DIR.resolve()
        tracked_res = subprocess.run(
            ["git", "ls-files", "-z", "assets"],
            cwd=REPO_ROOT,
            capture_output=True,
            check=False,
        )
        tracked_assets = {
            (REPO_ROOT / raw.decode("utf-8", errors="surrogateescape")).resolve()
            for raw in tracked_res.stdout.split(b"\x00")
            if raw
        } if tracked_res.returncode == 0 else set()
        for readme_name in ("README.md", "README.en.md"):
            readme_path = REPO_ROOT / readme_name
            self.assertTrue(readme_path.is_file())
            content = readme_path.read_text(encoding="utf-8").strip()
            targets = _extract_readme_images(content)
            self.assertGreaterEqual(len(targets), 1)
            for target in targets:
                self.assertFalse(target.lower().startswith(("http://", "https://", "data:")))
                decoded = urllib.parse.unquote(target)
                resolved = (readme_path.parent / decoded).resolve()
                self.assertTrue(resolved.is_relative_to(assets_resolved), f"{readme_name} image outside assets/: {target}")
                self.assertTrue(resolved.is_file(), f"{readme_name} missing image: {resolved}")
                if tracked_assets:
                    self.assertIn(resolved, tracked_assets, f"{readme_name} image is not git-tracked: {target}")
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
        skill_text = (REPO_ROOT / ".agents" / "skills" / "nawa-collab" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("actions", skill_text)
        self.assertIn("18 原创风格板", skill_text)
        self.assertNotIn("12 原创风格板", skill_text)

    def test_frontend_split_assets_exist_and_monoliths_removed(self) -> None:
        web_dir = REPO_ROOT / "app" / "web"
        index_html = (web_dir / "index.html").read_text(encoding="utf-8")
        js_refs = re.findall(r'<script\s+[^>]*src="(js/[^"]+)"', index_html)
        css_refs = re.findall(r'<link\s+[^>]*href="(css/[^"]+)"', index_html)
        self.assertEqual(len(js_refs), 11, f"Expected 11 split JS files in index.html, got {js_refs}")
        self.assertEqual(len(css_refs), 9, f"Expected 9 split CSS files in index.html, got {css_refs}")
        for rel in js_refs + css_refs:
            self.assertTrue((web_dir / rel).is_file(), f"Missing split frontend asset: {rel}")
        self.assertFalse((web_dir / "app.js").exists(), "Legacy monolithic app/web/app.js should be removed")
        self.assertFalse((web_dir / "styles.css").exists(), "Legacy monolithic app/web/styles.css should be removed")

    def test_hygiene_helpers_fences_parens_and_path_filtering(self) -> None:
        md = (
            "# Title [Link](docs/foo(1).md) and `code` ###\n"
            "~~~~md\n"
            "# Not A Heading\n"
            "```\n"
            "[bad](broken.md)\n"
            "```\n"
            "~~~~\n"
            "See [guide](docs/guide(v2).md)\n"
        )
        slugs = _collect_heading_slugs(md)
        self.assertIn("title-link-and-code", slugs)
        self.assertNotIn("not-a-heading", slugs)
        stripped = _strip_fenced_code(md)
        self.assertNotIn("broken.md", stripped)
        links = [m.group(1) for m in MD_LINK_RE.finditer(stripped)]
        self.assertIn("docs/foo(1).md", links)
        self.assertIn("docs/guide(v2).md", links)

        self.assertTrue(_is_skipped_repo_path(("dist", "foo.js"), is_tracked=False))
        self.assertFalse(_is_skipped_repo_path(("app", "dist", "foo.js"), is_tracked=False))
        self.assertFalse(_is_skipped_repo_path(("dist", "foo.js"), is_tracked=True))
        self.assertTrue(_is_skipped_repo_path(("app", "__pycache__", "x.pyc"), is_tracked=True))
        self.assertTrue(_is_skipped_repo_path(("sub", ".env"), is_tracked=False))


if __name__ == "__main__":
    unittest.main()
