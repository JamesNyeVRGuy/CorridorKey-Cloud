"""Selecting one engine must never import the other engine's model package.

Each case runs in a fresh interpreter so sys.modules starts clean.
"""

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

PRE = (
    "import sys, types\n"
    "import backend.service as s\n"
    "svc = s.CorridorKeyService()\n"
    "assert svc._select_impl().version == {version!r}\n"
)
POST = '\nprint("corridorkey" in sys.modules, "CorridorKeyModule" in sys.modules)\n'
ROOT = Path(__file__).resolve().parent.parent

# v1: stub the CorridorKeyModule loader so no torch/weights are needed, then run
# the real load path (_get_engine) to prove it stays on the v1 package.
V1_LOAD = textwrap.dedent(
    """
    be = types.ModuleType("CorridorKeyModule.backend")
    be.TORCH_EXT = ".pth"
    be._discover_checkpoint = lambda ext: "/x/model.pth"
    ie = types.ModuleType("CorridorKeyModule.inference_engine")
    ie.CorridorKeyEngine = lambda **kw: object()
    pkg = types.ModuleType("CorridorKeyModule"); pkg.__path__ = []
    sys.modules["CorridorKeyModule"] = pkg
    sys.modules["CorridorKeyModule.backend"] = be
    sys.modules["CorridorKeyModule.inference_engine"] = ie
    svc._get_engine()
    """
)

# v2: stub corridorkey.runtime.load_model so no weights are needed.
V2_LOAD = textwrap.dedent(
    """
    import backend.v2_engine as v2
    v2.load_runtime_model = lambda device: object()
    svc._get_engine()
    """
)


def _run(version, load):
    code = PRE.format(version=version) + load + POST
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={**os.environ, "CK_ENGINE_VERSION": version},
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    has_v2, has_v1 = proc.stdout.strip().splitlines()[-1].split()
    return has_v2 == "True", has_v1 == "True"


def test_v1_selected_never_imports_corridorkey():
    has_v2, has_v1 = _run("v1", V1_LOAD)
    assert has_v2 is False
    assert has_v1 is True  # the stubbed v1 package was the one loaded


def test_v2_selected_never_imports_corridorkeymodule():
    has_v2, has_v1 = _run("v2", V2_LOAD)
    assert has_v2 is True
    assert has_v1 is False


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_importing_service_imports_neither_engine_package(version):
    code = (
        "import sys, backend.service, backend.engine\n"
        "print('corridorkey' in sys.modules or 'CorridorKeyModule' in sys.modules)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={**os.environ, "CK_ENGINE_VERSION": version},
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "False"
