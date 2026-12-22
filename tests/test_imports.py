"""Smoke tests: verify all CorridorKey packages import without error.

These catch missing __init__.py files, broken relative imports, and
missing dependencies before any real logic runs.
"""


def test_import_corridorkey_module():
    import CorridorKeyModule  # noqa: F401


def test_import_color_utils():
    from CorridorKeyModule.core import color_utils  # noqa: F401


def test_import_inference_engine():
    from CorridorKeyModule import inference_engine  # noqa: F401


def test_import_model_transformer():
    from CorridorKeyModule.core import model_transformer  # noqa: F401


def test_import_videomama():
    import VideoMaMaInferenceModule  # noqa: F401


def test_import_videomama_inference():
    from VideoMaMaInferenceModule import inference  # noqa: F401


def test_import_vendored_corridorkey():
    from corridorkey import CorridorKeyV2  # noqa: F401


def test_import_corridorkey_runtime():
    from corridorkey.runtime import InferenceConfig, RuntimePaths, WriterConfig, load_model  # noqa: F401


def test_import_v2_engine():
    import backend.v2_engine  # noqa: F401


def test_import_service():
    import backend.service  # noqa: F401
