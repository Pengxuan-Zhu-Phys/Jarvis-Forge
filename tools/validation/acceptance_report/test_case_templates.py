"""Run with python -m unittest discover -s tools/validation/acceptance_report."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from case_templates import read_case, relative_path, resolve_cases


def edition(nodes):
    return {
        "example": {
            "cases": [
                dict(pytest=True, id=name, title="Default", definition={})
                for name in nodes
            ]
        }
    }


class TemplateTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.library = self.base / "library"
        self.nodes = [
            "tests/test_scan.py::Grid::test_coords[" + v + "]" for v in ("A", "B", "C")
        ]

    def test_isolated_edit_add_remove_and_order(self):
        a, b, c = self.nodes
        first = edition([a, b])
        self.assertEqual(2, resolve_cases(first, self.library, self.base / "first"))
        pa, pb, pc = [self.library / relative_path(node) for node in self.nodes]
        before = pb.read_bytes()
        custom = json.loads(pa.read_text())
        custom.update(
            title="Custom title",
            criterion="Every coordinate lies in the unit interval.",
            sections=["location", "criterion", "run", "result"],
        )
        pa.write_text(json.dumps(custom))
        preserved = pa.read_bytes()
        second = edition([b, c, a])
        self.assertEqual(3, resolve_cases(second, self.library, self.base / "second"))
        self.assertEqual(
            [s["title"] for s in second["example"]["cases"]],
            ["Default", "Default", "Custom title"],
        )
        self.assertTrue(pc.is_file())
        self.assertEqual(before, pb.read_bytes())
        self.assertEqual(preserved, pa.read_bytes())
        self.assertEqual(
            1, resolve_cases(edition([c]), self.library, self.base / "third")
        )
        self.assertEqual(preserved, pa.read_bytes())
        self.assertFalse((self.base / "third" / relative_path(a)).exists())

    def test_no_results_or_wrong_identity_in_templates(self):
        rel, doc = read_case(self.library, self.nodes[0])
        for patch in [
            dict(nodeid=self.nodes[1]),
            dict(status="passed"),
            dict(sections=["location", "run"]),
            dict(max_checks=-2),
        ]:
            (self.library / rel).write_text(json.dumps(dict(doc, **patch)))
            with self.assertRaises(ValueError):
                read_case(self.library, self.nodes[0])

    def test_duplicate_nodes(self):
        with self.assertRaises(ValueError):
            resolve_cases(edition([self.nodes[0]] * 2), self.library, self.base / "out")

    def test_parameter_identity_is_exact(self):
        nodes = [
            "tests/one.py::test_read[../../data/input]",
            "tests/one.py::test_read[data/input]",
            "tests/two.py::test_read[data/input]",
        ]
        self.assertEqual(len(nodes), len(set(map(relative_path, nodes))))
        for name in nodes:
            path, _ = read_case(self.library, name)
            self.assertTrue(
                (self.library / path).resolve().is_relative_to(self.library)
            )
