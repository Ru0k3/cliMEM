"""Repository hygiene guards: packaging, CI, and coverage configuration.

These tests pin the invariants the CI workflow relies on so config drift
(runtime/dev dependency mix-ups, stale action versions, a dropped
coverage floor, requirements/pyproject divergence) fails the suite
instead of silently weakening CI.
"""

import re
import unittest
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10; CI matrix runs 3.11+
    tomllib = None

ROOT = Path(__file__).resolve().parent.parent
DEV_ONLY_TOOLS = {"pytest", "pytest-cov", "coverage", "ruff", "pip-audit"}


def _requirement_names(lines):
    names = {}
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name = re.split(r"[<>=!~;\[ ]", line, maxsplit=1)[0].strip().lower()
        names[name] = line.replace(" ", "").lower()
    return names


@unittest.skipIf(tomllib is None, "tomllib requires Python 3.11+")
class PackagingHygieneTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
        cls.requirements = _requirement_names(
            (ROOT / "requirements.txt").read_text().splitlines()
        )

    def test_version_is_semver_at_least_0_2_0(self):
        version = self.pyproject["project"]["version"]
        parts = tuple(int(p) for p in version.split("."))
        self.assertEqual(len(parts), 3, f"not semver: {version}")
        self.assertGreaterEqual(parts, (0, 2, 0))

    def test_requires_python_covers_ci_matrix(self):
        spec = self.pyproject["project"]["requires-python"]
        match = re.search(r">=\s*3\.(\d+)", spec)
        self.assertIsNotNone(match, f"unparsable requires-python: {spec}")
        self.assertLessEqual(int(match.group(1)), 11)

    def test_requirements_match_pyproject_dependencies(self):
        declared = _requirement_names(self.pyproject["project"]["dependencies"])
        self.assertEqual(declared, self.requirements)

    def test_no_dev_tools_in_runtime_requirements(self):
        self.assertTrue(
            DEV_ONLY_TOOLS.isdisjoint(self.requirements),
            f"dev tools leaked into requirements.txt: "
            f"{DEV_ONLY_TOOLS & set(self.requirements)}",
        )

    def test_cognee_is_exact_pinned(self):
        self.assertIn("cognee", self.requirements)
        self.assertIn("==", self.requirements["cognee"])

    def test_dev_extra_has_test_tooling(self):
        dev = _requirement_names(
            self.pyproject["project"]["optional-dependencies"]["dev"]
        )
        self.assertTrue(DEV_ONLY_TOOLS.issubset(dev), f"dev extra: {sorted(dev)}")

    def test_coverage_config_has_branch_and_floor(self):
        coverage = self.pyproject["tool"]["coverage"]
        self.assertEqual(coverage["run"]["source"], ["app"])
        self.assertTrue(coverage["run"]["branch"])
        floor = coverage["report"]["fail_under"]
        self.assertGreater(floor, 0)
        self.assertLessEqual(floor, 100)

    def test_pytest_collects_only_test_modules(self):
        options = self.pyproject["tool"]["pytest"]["ini_options"]
        self.assertEqual(options["testpaths"], ["test"])
        self.assertEqual(options["python_files"], ["test_*.py"])


class CiWorkflowHygieneTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()

    def test_current_action_majors(self):
        for action in ("actions/checkout", "actions/setup-python",
                       "actions/upload-artifact"):
            match = re.search(rf"{re.escape(action)}@v(\d+)", self.ci)
            self.assertIsNotNone(match, f"{action} not used in CI")
            self.assertGreaterEqual(int(match.group(1)), 7, action)

    def test_python_matrix(self):
        for version in ("3.11", "3.12", "3.13"):
            self.assertIn(f'"{version}"', self.ci)

    def test_ci_runs_lint_security_and_full_suite(self):
        for needle in ("ruff check", "gitleaks", "pip-audit",
                       "python -m pytest", "--cov=app",
                       "test/fallback_test.py", "test/e2e.py"):
            self.assertIn(needle, self.ci)

    def test_no_dependabot(self):
        github = ROOT / ".github"
        self.assertFalse((github / "dependabot.yml").exists())
        self.assertFalse((github / "dependabot.yaml").exists())

    @unittest.skipIf(tomllib is None, "tomllib requires Python 3.11+")
    def test_ci_tool_pins_match_dev_extra(self):
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
        dev = _requirement_names(
            pyproject["project"]["optional-dependencies"]["dev"]
        )
        for tool in ("ruff", "pip-audit"):
            pin = dev[tool]
            self.assertIn("==", pin, f"{tool} must be exact-pinned in dev extra")
            self.assertIn(pin, self.ci.replace(" ", "").lower(),
                          f"CI does not install the pinned {pin}")


class GitignoreHygieneTests(unittest.TestCase):
    def test_secrets_and_artifacts_ignored(self):
        entries = {
            line.strip()
            for line in (ROOT / ".gitignore").read_text().splitlines()
            if line.strip() and not line.startswith("#")
        }
        for entry in (".env", "__pycache__/", ".coverage", "htmlcov/",
                      ".pytest_cache/", ".ruff_cache/"):
            self.assertIn(entry, entries)
        self.assertIn("!.env.example", entries)

    def test_no_duplicate_entries(self):
        lines = [
            line.strip()
            for line in (ROOT / ".gitignore").read_text().splitlines()
            if line.strip() and not line.startswith("#")
        ]
        self.assertEqual(len(lines), len(set(lines)))


if __name__ == "__main__":
    unittest.main()
