"""Structural validation tests for pyproject.toml configuration.

Validates that the pyproject.toml correctly defines the CUDA extra,
scoped index sources, conflict groups, and the CorridorKey 2.0 dependency
set (vendored wheel package, v2 runtime pins) to eliminate lockfile drift.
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

PYPROJECT_PATH = Path(__file__).resolve().parents[1] / "pyproject.toml"


@pytest.fixture(scope="module")
def pyproject() -> dict:
    """Parse and return the pyproject.toml as a dict."""
    with open(PYPROJECT_PATH, "rb") as f:
        return tomllib.load(f)


# ---------------------------------------------------------------------------
# Requirement 2.1, 2.2: CUDA optional extra
# ---------------------------------------------------------------------------


class TestCudaExtra:
    """Validates: Requirements 1.2, 1.3, 2.1, 2.2, 2.3"""

    def test_cuda_extra_contains_torch(self, pyproject: dict) -> None:
        cuda_deps = pyproject["project"]["optional-dependencies"]["cuda"]
        assert "torch==2.8.0" in cuda_deps

    def test_cuda_extra_contains_torchvision(self, pyproject: dict) -> None:
        cuda_deps = pyproject["project"]["optional-dependencies"]["cuda"]
        assert "torchvision==0.23.0" in cuda_deps


# ---------------------------------------------------------------------------
# CorridorKey 2.0: the v1 MLX extra is gone
# ---------------------------------------------------------------------------


class TestMlxExtraRemoved:
    """v2 requires CUDA unconditionally, and corridorkey-mlx needs numpy>=2,
    which conflicts with the v2 numpy<2 pin — the extra must stay removed."""

    def test_mlx_extra_is_absent(self, pyproject: dict) -> None:
        extras = pyproject["project"]["optional-dependencies"]
        assert "mlx" not in extras

    def test_corridorkey_mlx_has_no_source(self, pyproject: dict) -> None:
        sources = pyproject["tool"]["uv"]["sources"]
        assert "corridorkey-mlx" not in sources


# ---------------------------------------------------------------------------
# Requirement 2.3: pytorch index scoped to cuda extra
# ---------------------------------------------------------------------------


class TestPytorchIndex:
    """Validates: Requirements 2.3"""

    def test_pytorch_index_has_cuda_extra(self, pyproject: dict) -> None:
        indexes = pyproject["tool"]["uv"]["index"]
        pytorch_entries = [idx for idx in indexes if idx.get("name") == "pytorch"]
        assert len(pytorch_entries) == 1, "Expected exactly one pytorch index entry"
        assert pytorch_entries[0].get("extra") == "cuda"


# ---------------------------------------------------------------------------
# Requirement 2.1, 2.3: torch/torchvision source overrides scoped to cuda
# ---------------------------------------------------------------------------


class TestUvSources:
    """Validates: Requirements 1.3, 2.1, 2.3"""

    def test_torch_source_has_cuda_extra(self, pyproject: dict) -> None:
        sources = pyproject["tool"]["uv"]["sources"]
        torch_src = sources["torch"]
        cuda_entry = next(s for s in torch_src if s.get("extra") == "cuda")
        assert cuda_entry["index"] == "pytorch"

    def test_torchvision_source_has_cuda_extra(self, pyproject: dict) -> None:
        sources = pyproject["tool"]["uv"]["sources"]
        tv_src = sources["torchvision"]
        cuda_entry = next(s for s in tv_src if s.get("extra") == "cuda")
        assert cuda_entry["index"] == "pytorch"

    def test_torch_source_has_rocm_extra(self, pyproject: dict) -> None:
        sources = pyproject["tool"]["uv"]["sources"]
        torch_src = sources["torch"]
        rocm_entry = next(s for s in torch_src if s.get("extra") == "rocm")
        assert rocm_entry["index"] == "pytorch-rocm"

    def test_torchvision_source_has_rocm_extra(self, pyproject: dict) -> None:
        sources = pyproject["tool"]["uv"]["sources"]
        tv_src = sources["torchvision"]
        rocm_entry = next(s for s in tv_src if s.get("extra") == "rocm")
        assert rocm_entry["index"] == "pytorch-rocm"


# ---------------------------------------------------------------------------
# Conflict group between cuda and rocm
# ---------------------------------------------------------------------------


class TestConflicts:
    def test_cuda_rocm_conflict_declared(self, pyproject: dict) -> None:
        conflicts = pyproject["tool"]["uv"]["conflicts"]
        # conflicts is a list of conflict groups; each group is a list of dicts
        extras_in_groups = [
            {entry["extra"] for entry in group} for group in conflicts if all("extra" in entry for entry in group)
        ]
        assert {"cuda", "rocm"} in extras_in_groups, "Expected a conflict group containing the 'cuda' and 'rocm' extras"


# ---------------------------------------------------------------------------
# CorridorKey 2.0 dependency set
# ---------------------------------------------------------------------------


def _dep_name(dep: str) -> str:
    """Extract the bare distribution name from a PEP 508 requirement string."""
    base = dep.split(";")[0].strip()
    if " @ " in base:  # direct URL reference: keep the name before the URL
        base = base.split(" @ ")[0]
    for sep in ("==", ">=", "<=", "~=", "!=", ">", "<"):
        base = base.split(sep)[0]
    return base.strip()


class TestV2Dependencies:
    def test_version_is_2(self, pyproject: dict) -> None:
        assert pyproject["project"]["version"] == "2.0.0"

    def test_timm_is_plain_pypi(self, pyproject: dict) -> None:
        deps = pyproject["project"]["dependencies"]
        timm_entries = [d for d in deps if _dep_name(d) == "timm"]
        assert timm_entries == ["timm>=1.0"]
        sources = pyproject["tool"]["uv"]["sources"]
        assert "timm" not in sources, "timm must resolve from PyPI, not the v1 git fork"

    def test_v2_runtime_pins_present(self, pyproject: dict) -> None:
        names = {_dep_name(d) for d in pyproject["project"]["dependencies"]}
        for required in ("safetensors", "scipy", "transformers", "timm", "einops", "numpy", "opencv-python"):
            assert required in names, f"missing v2 runtime dep: {required}"

    def test_utils3d_is_inline_git_dep(self, pyproject: dict) -> None:
        deps = pyproject["project"]["dependencies"]
        utils3d_entries = [d for d in deps if _dep_name(d) == "utils3d"]
        assert len(utils3d_entries) == 1, "utils3d must be declared exactly once"
        assert "EasternJournalist/utils3d" in utils3d_entries[0]
        assert "83bfa5bda008803f6521ce9547f94023b8afeddd" in utils3d_entries[0]

    def test_v1_pipeline_deps_removed(self, pyproject: dict) -> None:
        names = {_dep_name(d) for d in pyproject["project"]["dependencies"]}
        for removed in ("diffusers", "accelerate", "peft", "PIMS", "easydict", "imageio", "kornia", "matplotlib", "av"):
            assert removed not in names, f"v1 pipeline dep should be removed: {removed}"
        assert "v1" not in pyproject["project"]["optional-dependencies"]

    def test_wheel_packages_is_corridorkey_only(self, pyproject: dict) -> None:
        packages = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"]
        assert packages == ["corridorkey"]

    def test_ruff_excludes_vendored_code(self, pyproject: dict) -> None:
        excludes = pyproject["tool"]["ruff"]["extend-exclude"]
        assert "corridorkey/" in excludes
        assert "third_party/" in excludes
        assert "gvm_core/" in excludes
        assert "VideoMaMaInferenceModule/" in excludes


# ---------------------------------------------------------------------------
# Requirement 6.3: triton-windows platform-conditional dependency preserved
# ---------------------------------------------------------------------------


class TestTritonWindowsPreserved:
    """Validates: Requirements 6.3"""

    def test_triton_windows_in_base_deps(self, pyproject: dict) -> None:
        deps = pyproject["project"]["dependencies"]
        triton_entries = [d for d in deps if "triton-windows" in d]
        assert len(triton_entries) == 1, "Expected exactly one triton-windows dependency"

    def test_triton_windows_has_win32_marker(self, pyproject: dict) -> None:
        deps = pyproject["project"]["dependencies"]
        triton_entries = [d for d in deps if "triton-windows" in d]
        assert "sys_platform == 'win32'" in triton_entries[0]


# ---------------------------------------------------------------------------
# Requirement 7.1: dev dependency group preserved
# ---------------------------------------------------------------------------


class TestDevDependencyGroup:
    """Validates: Requirements 7.1"""

    def test_dev_group_contains_pytest(self, pyproject: dict) -> None:
        dev = pyproject["dependency-groups"]["dev"]
        assert "pytest" in dev

    def test_dev_group_contains_pytest_cov(self, pyproject: dict) -> None:
        dev = pyproject["dependency-groups"]["dev"]
        assert "pytest-cov" in dev

    def test_dev_group_contains_ruff(self, pyproject: dict) -> None:
        dev = pyproject["dependency-groups"]["dev"]
        assert "ruff" in dev


# ---------------------------------------------------------------------------
# Requirement 7.2: docs dependency group preserved
# ---------------------------------------------------------------------------


class TestDocsDependencyGroup:
    """Validates: Requirements 7.2"""

    def test_docs_group_contains_zensical(self, pyproject: dict) -> None:
        docs = pyproject["dependency-groups"]["docs"]
        zensical_entries = [d for d in docs if "zensical" in d]
        assert len(zensical_entries) == 1
        assert "zensical>=0.0.24" in zensical_entries[0]
