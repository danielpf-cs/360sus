from pathlib import Path
import re
import tomllib
import unittest


ROOT = Path(__file__).resolve().parents[1]


class InstallationMetadataTests(unittest.TestCase):
    def test_documented_and_ci_extras_are_declared(self):
        config = tomllib.loads((ROOT / "pyproject.toml").read_text())
        declared = set(config["project"]["optional-dependencies"])
        sources = [ROOT / "README.md", ROOT / "docs" / "serving-pilot.md",
                   ROOT / ".github" / "workflows" / "ci.yml"]
        references = []
        for path in sources:
            text = path.read_text()
            references.extend(re.findall(r"pip install -e [\"']?\.\[([^\]]+)\]", text))
        self.assertTrue(references)
        for reference in references:
            with self.subTest(extras=reference):
                self.assertTrue(set(reference.split(",")) <= declared)

    def test_psycopg_is_a_base_dependency(self):
        config = tomllib.loads((ROOT / "pyproject.toml").read_text())
        self.assertTrue(any(dep.startswith("psycopg[") for dep in config["project"]["dependencies"]))
        self.assertNotIn("serving", config["project"]["optional-dependencies"])


if __name__ == "__main__":
    unittest.main()
