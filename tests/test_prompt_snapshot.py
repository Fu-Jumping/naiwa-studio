from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from typing import Any

from app.presets_loader import load_presets
from app.prompt_compiler import CompileRequest, compile_generation_tasks

REPO_ROOT = Path(__file__).resolve().parent.parent
CASES_PATH = REPO_ROOT / "tools" / "visual_regression" / "cases.json"
SNAPSHOT_PATH = REPO_ROOT / "tests" / "fixtures" / "prompt_snapshot.json"


def _rel_posix(path: Path) -> str:
    try:
        return path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def _build_snapshot_payload() -> dict[str, list[dict[str, Any]]]:
    presets = load_presets(REPO_ROOT)
    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    out: dict[str, list[dict[str, Any]]] = {}
    for case in sorted(cases, key=lambda c: c["id"]):
        req = CompileRequest(
            char_ids=list(case["char_ids"]),
            gen_mode=str(case.get("gen_mode", "single")),
            scene_text=str(case.get("scene_text", "")),
            scene_preset_id=str(case.get("scene_preset_id", "free")),
            action_preset_id=str(case.get("action_preset_id", "none")),
            style_mode=str(case.get("style_mode", "world")),
            style_id=case.get("style_id"),
            custom_style_text=str(case.get("custom_style_text", "")),
            ratio=str(case.get("ratio", "3:4")),
            solid_bg=bool(case.get("solid_bg", False)),
            force_solid_bg=bool(case.get("force_solid_bg", False)),
            force_preset_lighting=bool(case.get("force_preset_lighting", False)),
            auto_yield_bg=bool(case.get("auto_yield_bg", True)),
            auto_yield_light=bool(case.get("auto_yield_light", True)),
            quality=str(case.get("quality", "turbo")),
        )
        tasks = compile_generation_tasks(req, presets)
        out[case["id"]] = [
            {
                "target_char_ids": list(t.target_char_ids),
                "label": t.label,
                "reference_strategy": t.reference_strategy,
                "canvas_size": list(t.canvas_size),
                "canvas_color": list(t.canvas_color),
                "reference_images": [_rel_posix(p) for p in t.reference_images],
                "instruction": t.instruction,
                "conflicts_resolved": list(t.conflicts_resolved),
                "slots_used": dict(t.slots_used),
                "style_name": t.style_name,
                "style_ref_is_board": bool(t.style_ref_is_board),
            }
            for t in tasks
        ]
    return out


def _first_diff(expected: Any, actual: Any, path: str = "$") -> str | None:
    if type(expected) is not type(actual):
        return f"{path}: type {type(expected).__name__} != {type(actual).__name__} ({expected!r} vs {actual!r})"
    if isinstance(expected, dict):
        keys_e = sorted(expected.keys())
        keys_a = sorted(actual.keys())
        if keys_e != keys_a:
            return f"{path}: keys {keys_e!r} != {keys_a!r}"
        for k in keys_e:
            diff = _first_diff(expected[k], actual[k], f"{path}.{k}")
            if diff:
                return diff
        return None
    if isinstance(expected, list):
        if len(expected) != len(actual):
            return f"{path}: len {len(expected)} != {len(actual)}"
        for idx, (e, a) in enumerate(zip(expected, actual)):
            diff = _first_diff(e, a, f"{path}[{idx}]")
            if diff:
                return diff
        return None
    if expected != actual:
        return f"{path}: {expected!r} != {actual!r}"
    return None


class TestPromptSnapshot(unittest.TestCase):
    def test_cases_compile_match_snapshot(self) -> None:
        actual = _build_snapshot_payload()
        if os.environ.get("NAIWA_UPDATE_SNAPSHOT") == "1":
            SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
            SNAPSHOT_PATH.write_text(
                json.dumps(actual, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
                encoding="utf-8",
            )
            self.skipTest(f"Updated prompt snapshot at {SNAPSHOT_PATH}")

        self.assertTrue(
            SNAPSHOT_PATH.is_file(),
            f"Missing prompt snapshot: {SNAPSHOT_PATH}. Run with NAIWA_UPDATE_SNAPSHOT=1 first.",
        )
        expected = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))

        self.assertEqual(sorted(expected.keys()), sorted(actual.keys()), "Case ID list changed")
        for cid in sorted(expected.keys()):
            diff = _first_diff(expected[cid], actual[cid], f"{cid}")
            self.assertIsNone(diff, f"Prompt snapshot mismatch for {cid}: {diff}")


if __name__ == "__main__":
    unittest.main()
