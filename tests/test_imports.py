"""Smoke tests: verify all CorridorKey packages import without error.

These catch missing __init__.py files, broken relative imports, and
missing dependencies before any real logic runs.
"""


def test_import_vendored_corridorkey():
    from corridorkey import CorridorKeyV2  # noqa: F401


def test_import_corridorkey_runtime():
    from corridorkey.runtime import InferenceConfig, RuntimePaths, WriterConfig, load_model  # noqa: F401


def test_import_v2_engine():
    import backend.v2_engine  # noqa: F401


def test_import_service():
    import backend.service  # noqa: F401
