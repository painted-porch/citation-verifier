"""
The citation verifier reaches Marcus through one module, and only through the toolkit.

ADR-0013 (painted-porch/marcus) says an extension reaches the kernel the same
way every other client does: over MCP, through ``marcus-toolkit``, against a
tagged kernel release. Since painted-porch/marcus#943 this package lives in
its own repository and imports no kernel code at all.

The guard has three parts. No file in the package or its tests imports the
kernel's ``src`` package. Only ``citation_verifier/kernel.py`` imports
``marcus_toolkit``, so the dependency is auditable in one place. And
``kernel.py`` takes exactly the declared names from it.

What the guard covers, and what it deliberately does not
(painted-porch/marcus#913): it walks every ``.py`` file inside the package
directory, because those are the modules importable as
``citation_verifier.<name>``. A ``.py`` file beside ``pyproject.toml`` is
outside its view on purpose and is named as a packaging mistake by
``test_no_stray_module_beside_the_package``.
"""

import ast
import importlib
import pkgutil
from pathlib import Path
from typing import Dict, Set

import pytest

import citation_verifier
from citation_verifier import kernel

pytestmark = pytest.mark.unit

PACKAGE_DIR = Path(citation_verifier.__file__).parent
#: The repository root, holding ``pyproject.toml``, the package and the tests.
REPO_DIR = PACKAGE_DIR.parent
#: The whole surface: the toolkit's MCP client and the error it raises.
DECLARED: Dict[str, Set[str]] = {
    "marcus_toolkit.client": {"MarcusClientError", "MarcusMCPClient"},
}


def _imports(path: Path, prefix: str) -> Dict[str, Set[str]]:
    """Map each imported module under ``prefix`` to the names taken from it."""
    found: Dict[str, Set[str]] = {}
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module == prefix or node.module.startswith(prefix + "."):
                found.setdefault(node.module, set()).update(a.name for a in node.names)
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == prefix or alias.name.startswith(prefix + "."):
                    found.setdefault(alias.name, set()).add("*")
    return found


class TestOneDoorToMarcus:
    """Every Marcus import goes through ``kernel.py``, and only the declared ones."""

    def test_nothing_imports_kernel_code(self) -> None:
        """Nothing in the package or tests imports the kernel (``src``, ``marcus_mcp``).

        The kernel installs both top-level names. Subpackages are walked too.
        Dynamic imports (``importlib.import_module``) are outside an import
        guard's reach; the CI ``checks`` job closes that gap by running every
        test in an environment where kernel code cannot be imported at all.
        """
        files = list(PACKAGE_DIR.rglob("*.py")) + list(REPO_DIR.glob("tests/**/*.py"))
        offenders = {
            str(p.relative_to(REPO_DIR)): found
            for p in files
            for found in [{**_imports(p, "src"), **_imports(p, "marcus_mcp")}]
            if found
        }
        assert offenders == {}

    def test_no_module_but_kernel_imports_the_toolkit(self) -> None:
        """A second import site is a side door; the guard names it."""
        offenders = {
            p.name: _imports(p, "marcus_toolkit")
            for p in PACKAGE_DIR.rglob("*.py")
            if p.name != "kernel.py" and _imports(p, "marcus_toolkit")
        }
        assert offenders == {}

    def test_kernel_imports_exactly_the_declared_surface(self) -> None:
        """The README's list and the code agree."""
        assert _imports(PACKAGE_DIR / "kernel.py", "marcus_toolkit") == DECLARED

    def test_kernel_exports_what_the_modules_use(self) -> None:
        """Every name in ``__all__`` resolves."""
        for name in kernel.__all__:
            assert getattr(kernel, name) is not None

    def test_every_module_imports(self) -> None:
        """Packaging smoke test: each module loads with no kernel installed."""
        for info in pkgutil.walk_packages([str(PACKAGE_DIR)], "citation_verifier."):
            importlib.import_module(info.name)

    def test_nothing_on_the_surface_is_private(self) -> None:
        """painted-porch/marcus#910: the surface names public API only."""
        assert not any(
            name.startswith("_") for names in DECLARED.values() for name in names
        )

    def test_no_stray_module_beside_the_package(self) -> None:
        """painted-porch/marcus#913: no ``.py`` beside ``pyproject.toml``."""
        strays = sorted(p.name for p in REPO_DIR.glob("*.py"))
        assert strays == []
