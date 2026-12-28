from __future__ import annotations

import unittest
from pathlib import Path

from app.backends import _use_single_pose_char_ref
from app.prompt_compiler import CompiledTask


def _task(strategy: str, size: tuple[int, int], chars: list[str]) -> CompiledTask:
    return CompiledTask(
        target_char_ids=chars,
        label="t",
        reference_strategy=strategy,
        canvas_size=size,
        canvas_color=(255, 255, 255),
        reference_images=[Path("x.png")],
        instruction="",
    )


class TestSinglePoseCharRef(unittest.TestCase):
    def test_scene_canvases_always_use_one_pose(self) -> None:
        # Portrait single-character scenes used to get the full 3-view sheet and sometimes painted 2-3 copies
        for strategy in ("blank_canvas_first", "custom_single_canvas", "direct_style_embed"):
            self.assertTrue(_use_single_pose_char_ref(_task(strategy, (896, 1184), ["naiwa"]), "naiwa"), strategy)
            self.assertTrue(_use_single_pose_char_ref(_task(strategy, (1344, 768), ["naiwa"]), "naiwa"), strategy)

    def test_sticker_keeps_previous_rule(self) -> None:
        self.assertFalse(_use_single_pose_char_ref(_task("solid_white_canvas", (1024, 1024 + 160), ["naiwa"]), "naiwa"))
        self.assertTrue(_use_single_pose_char_ref(_task("solid_white_canvas", (1024, 1024), ["naiwa"]), "naiwa"))
        self.assertTrue(
            _use_single_pose_char_ref(_task("solid_white_canvas", (896, 1184), ["naiwa", "naidan"]), "naiwa")
        )
        self.assertTrue(_use_single_pose_char_ref(_task("solid_white_canvas", (896, 1184), ["naifen"]), "naifen"))


if __name__ == "__main__":
    unittest.main()
