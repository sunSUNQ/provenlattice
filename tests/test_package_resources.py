"""Permanent install-artifact regression wrapper (Issue Pilot #228).

Issue #228 requires a lasting regression for the three public Evidence
Projection JSON Schemas in *real* installations (wheel, sdist, sdist->wheel and
source-ZIP), not an assertion that the source tree happens to contain them.

The heavy lifting lives in ``tests/verify_package_resources.py``, a standalone
script that builds and installs distributions in clean venvs.  This wrapper
runs it from the ordinary unittest suite so the existing CI jobs
(``python -m unittest discover -s tests``) execute the regression on Windows
and Linux without asking for a workflow-file change (the product App has no
``workflows`` permission).

The script needs the ``build`` frontend.  If the running interpreter does not
provide it, the wrapper provisions a throwaway tool venv.  That provisioning
needs network access, as does the distribution build itself; on a developer
machine without network the test skips with an explicit reason, while in CI
(GitHub Actions sets ``CI``) a provisioning failure is a hard failure so the
coverage cannot silently disappear.
"""

import os
import subprocess
import sys
import tempfile
import unittest
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tests" / "verify_package_resources.py"


def _tool_python(tmp: Path) -> tuple[Path, str | None]:
    """Return an interpreter that can run the verification script.

    Prefers the current interpreter when the real ``build`` frontend is
    importable; otherwise creates a disposable venv and installs it there.
    ``spec.origin`` must be set: a local ``build/`` directory left by an
    earlier wheel step is only a namespace package and must not be mistaken
    for the installed frontend.
    """
    import importlib.util

    spec = importlib.util.find_spec("build")
    if spec is not None and spec.origin is not None:
        return Path(sys.executable), None

    venv_dir = tmp / "tool-venv"
    venv.EnvBuilder(with_pip=True, symlinks=os.name != "nt").create(venv_dir)
    python = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    proc = subprocess.run(
        [
            str(python), "-m", "pip", "install",
            "--disable-pip-version-check", "--no-input", "--quiet",
            "build",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        return python, (proc.stderr or proc.stdout)[-2000:]
    return python, None


class PackageResourceInstallRegression(unittest.TestCase):
    maxDiff = None

    def test_public_schemas_survive_real_installs(self):
        with tempfile.TemporaryDirectory(prefix="pl-package-resources-test-") as raw:
            tmp = Path(raw)
            python, provision_error = _tool_python(tmp)
            if provision_error is not None:
                reason = f"cannot provision the 'build' frontend: {provision_error}"
                if os.environ.get("CI"):
                    self.fail(reason)
                self.skipTest(f"offline developer environment: {reason}")

            proc = subprocess.run(
                [str(python), str(SCRIPT)],
                cwd=ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(
                proc.returncode,
                0,
                msg=(
                    "distribution resource regression failed:\n"
                    + proc.stdout[-6000:]
                    + "\n--- stderr ---\n"
                    + proc.stderr[-6000:]
                ),
            )


if __name__ == "__main__":
    unittest.main()