"""Property-based test for non-torch dependency preservation.

# Feature: uv-lock-drift-fix, Property 2: Non-torch dependency preservation

Validates: Requirements 6.1, 6.2, 6.3
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

if sys.version_info >= (3, 11):
    import tomllib
else:
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ImportError:
        pytest.skip("tomli required for Python < 3.11", allow_module_level=True)

from hypothesis import given, settings
from hypothesis import strategies as st

PYPROJECT_PATH = Path(__file__).resolve().parents[1] / "pyproject.toml"

# v2 base dependencies (non-torch, non-torchvision) that MUST be preserved in
# pyproject.toml. Mirrors the "CorridorKey 2.0 runtime" and CLI/node-agent
# sections of the base dependency list; torch/torchvision/triton-windows are
# excluded by design (this is the non-torch preservation property).
KNOWN_V2_NON_TORCH_DEPS: list[str] = [
    "numpy>=1.26,<2",
    "opencv-python>=4.11",
    "transformers>=4.57,<5",
    "timm>=1.0",
    "safetensors>=0.6",
    "huggingface-hub>=0.36",
    "einops>=0.8",
    "scipy>=1.16",
    "Pillow>=11",
    "tqdm>=4.67",
    "utils3d @ git+https://github.com/EasternJournalist/utils3d.git@83bfa5bda008803f6521ce9547f94023b8afeddd",
    "setuptools",
    "typer>=0.12",
    "rich>=13",
    "httpx>=0.27",
    "python-dotenv>=1.0",
    "psutil>=5.9",
    "pystray>=0.19",
    "desktop-notifier>=5.0",
]


def _parse_base_dependencies() -> list[str]:
    """Parse the current pyproject.toml and return the base dependencies list."""
    with open(PYPROJECT_PATH, "rb") as f:
        data = tomllib.load(f)
    return data["project"]["dependencies"]


def _normalize_dep(dep: str) -> str:
    """Normalize a dependency string for comparison.

    Lowercases the package name portion (before any version specifier or marker),
    strips whitespace, and normalizes underscores to hyphens in the package name.
    """
    return dep.strip().lower().replace("_", "-")


def _dep_present(dep: str, dep_list: list[str]) -> bool:
    """Check if a dependency string is present in a list, using normalized comparison."""
    normalized = _normalize_dep(dep)
    return any(_normalize_dep(d) == normalized for d in dep_list)


# --- Property-based test ---


@settings(max_examples=200)
@given(dep=st.sampled_from(KNOWN_V2_NON_TORCH_DEPS))
def test_non_torch_dependency_preserved(dep: str) -> None:
    """For any non-torch, non-torchvision dependency from the v2 base
    dependency list, that dependency (with identical name and version
    constraint) shall appear in the pyproject.toml base dependencies.

    **Validates: Requirements 6.1, 6.2, 6.3**
    """
    current_deps = _parse_base_dependencies()
    assert _dep_present(dep, current_deps), (
        f"Dependency {dep!r} from the v2 base dependency list is missing "
        f"or has a different version constraint in the current base dependencies.\n"
        f"Current dependencies: {current_deps}"
    )
