from types import SimpleNamespace

import backend.service as service_module
from web.shared.gpu_subprocess import gpu_worker_main


def test_gpu_subprocess_forwards_prepass_engine_params_and_outputs(monkeypatch):
    calls = []
    clip = SimpleNamespace(name="clip", state=SimpleNamespace(value="READY"))

    class Service:
        def detect_device(self):
            return "cuda"

        def scan_clips(self, _clips_dir):
            return [clip]

        def run_inference(self, _clip, inf_params, **kwargs):
            calls.append({"params": inf_params, **kwargs})

        def unload_engines(self):
            pass

    monkeypatch.setattr(service_module, "CorridorKeyService", Service, raising=False)

    class Queue:
        def __init__(self, items=()):
            self.items = list(items)
            self.results = []

        def get(self):
            return self.items.pop(0)

        def put(self, value):
            self.results.append(value)

    task = Queue(
        [
            {
                "action": "run",
                "clips_dir": "/clips",
                "job": {
                    "id": "job-1",
                    "job_type": "inference",
                    "clip_name": "clip",
                    "engine": "v1",
                    "params": {
                        "inference_params": {"engine": "v1", "despill_strength": 0.3},
                        "output_config": {"fg_enabled": True, "comp_enabled": False},
                    },
                },
            },
            {"action": "stop"},
        ]
    )
    results = Queue()

    gpu_worker_main(0, task, results)

    assert len(calls) == 1
    assert calls[0]["params"].engine == "v1"
    assert calls[0]["params"].despill_strength == 0.3
    assert calls[0]["output_config"].fg_enabled is True
    assert calls[0]["output_config"].comp_enabled is False
