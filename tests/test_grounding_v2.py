from __future__ import annotations

import unittest

from aif.grounding import (
    CompositeGrounding, GroundedElement, GroundedScene, GroundingPolicy,
    fuse_elements, match_score,
)


def element(element_id, text, bounds, source, confidence=0.8, role="button"):
    return GroundedElement(element_id, role, text, bounds,
                           (bounds[0] + bounds[2] // 2, bounds[1] + bounds[3] // 2),
                           confidence, source, True)


class GroundingV2Tests(unittest.TestCase):
    def test_stable_key_survives_small_bbox_jitter(self):
        a = element("a", "保存", (0, 0, 100, 40), "a11y")
        b = element("b", "保存", (3, 2, 100, 40), "a11y")
        self.assertEqual(a.stable_key, b.stable_key)

    def test_fingerprint_changes_with_scene_content(self):
        one = GroundedScene("x", (element("a", "保存", (0, 0, 100, 40), "a11y"),))
        same = GroundedScene("x", (element("b", "保存", (1, 1, 100, 40), "a11y"),))
        other = GroundedScene("x", (element("a", "取消", (0, 0, 100, 40), "a11y"),))
        self.assertEqual(one.fingerprint, same.fingerprint)
        self.assertNotEqual(one.fingerprint, other.fingerprint)

    def test_hungarian_fusion_merges_matching_controls_only(self):
        a11y = element("a1", "保存", (0, 0, 100, 40), "a11y", 0.9)
        ocr = element("o1", "保存", (2, 1, 99, 39), "ocr", 0.5)
        unrelated = element("o2", "取消", (300, 300, 100, 40), "ocr", 0.6)
        fused = fuse_elements([a11y, ocr, unrelated])
        self.assertEqual(len(fused), 2)
        save = next(item for item in fused if item.text == "保存")
        self.assertEqual(save.source, "a11y")
        self.assertEqual(save.stable_key, a11y.stable_key)
        self.assertGreater(save.confidence, 0.5)

    def test_same_text_at_different_locations_is_not_merged(self):
        left = element("a", "OK", (0, 0, 20, 20), "a11y")
        right = element("b", "OK", (200, 200, 20, 20), "ocr")
        fused = fuse_elements([left, right])
        self.assertEqual(len(fused), 2)

    def test_rectangular_assignment_keeps_unmatched_controls(self):
        left = [
            element("a", "保存", (0, 0, 100, 40), "a11y"),
            element("b", "取消", (200, 0, 100, 40), "a11y"),
            element("c", "删除", (400, 0, 100, 40), "a11y"),
        ]
        right = [
            element("o1", "保存", (2, 1, 99, 39), "ocr", 0.5),
            element("o2", "删除", (402, 1, 99, 39), "ocr", 0.5),
        ]
        fused = fuse_elements(left + right)
        self.assertEqual(len(fused), 3)
        self.assertEqual({item.text for item in fused}, {"保存", "取消", "删除"})

    def test_fuzzy_locate_matches_related_text(self):
        scene = GroundedScene("x", (
            element("a", "Save file", (0, 0, 100, 40), "a11y", 0.9),))
        found = CompositeGrounding.locate(scene, "save")
        self.assertIsNotNone(found)
        self.assertEqual(found.id, "a")
        self.assertGreater(match_score("save", found), 0.8)

    def test_policy_rejects_non_actionable_and_low_confidence(self):
        scene = GroundedScene("x", (
            GroundedElement("a", "button", "保存", (0, 0, 10, 10), (5, 5),
                            0.9, "a11y", actionable=False),))
        self.assertIsNone(CompositeGrounding.locate(scene, "保存"))
        self.assertIsNotNone(CompositeGrounding.locate(
            scene, "保存", GroundingPolicy(require_actionable=False)))


if __name__ == "__main__":
    unittest.main()
