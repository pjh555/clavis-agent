from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np

from aif.causal_discovery import CausalDiscovery


class CausalDiscoveryTests(unittest.TestCase):
    def test_discovers_collider(self):
        with tempfile.TemporaryDirectory() as temp:
            discovery = CausalDiscovery(Path(temp) / "aif.sqlite3")
            rng = np.random.default_rng(42)
            for _ in range(320):
                x = float(rng.normal())
                y = float(rng.normal())
                z = x + y + float(rng.normal(scale=0.2))
                discovery.observe("collider", {"x": x, "y": y, "z": z})
            result = discovery.discover(
                "collider", alpha=0.01, max_cond=1, method="linear")
            edges = {(edge.source, edge.target): edge
                     for edge in result.edges}
            self.assertNotIn(("x", "y"), edges)
            self.assertNotIn(("y", "x"), edges)
            self.assertEqual(edges[("x", "z")].kind, "directed")
            self.assertEqual(edges[("y", "z")].kind, "directed")
            self.assertTrue(result.v_structures)

    def test_chain_skeleton_and_temporal_orientation(self):
        with tempfile.TemporaryDirectory() as temp:
            discovery = CausalDiscovery(Path(temp) / "aif.sqlite3")
            rng = np.random.default_rng(7)
            for _ in range(420):
                before_x = float(rng.normal())
                after_y = 2.0 * before_x + float(rng.normal(scale=0.2))
                after_z = 1.5 * after_y + float(rng.normal(scale=0.2))
                discovery.observe_transition("chain", {
                    "x": before_x}, {"y": after_y, "z": after_z})
            result = discovery.discover(
                "chain", alpha=0.01, max_cond=2, method="linear")
            edges = {(edge.source, edge.target): edge
                     for edge in result.edges}
            self.assertNotIn(("before_x", "after_z"), edges)
            self.assertNotIn(("after_z", "before_x"), edges)
            self.assertEqual(
                edges[("before_x", "after_y")].kind, "directed")
            self.assertIn(("after_y", "after_z"), edges)

    def test_nonlinear_method_and_persistence(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "aif.sqlite3"
            discovery = CausalDiscovery(path)
            rng = np.random.default_rng(3)
            for _ in range(180):
                x = float(rng.uniform(-2, 2))
                y = x * x + float(rng.normal(scale=0.15))
                discovery.observe("nonlinear", {"x": x, "y": y})
            result = discovery.discover("nonlinear", method="knn",
                                        alpha=0.01, max_cond=1)
            self.assertEqual(len(result.variables), 2)
            self.assertTrue(result.edges)
            reloaded = CausalDiscovery(path)
            again = reloaded.discover("nonlinear", method="knn", max_cond=1)
            self.assertEqual(result.samples, again.samples)


if __name__ == "__main__":
    unittest.main()
