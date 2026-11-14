import pytest


class _InertLogCapture:
    """Stands in for a pod log capture: no socket, no file, no thread."""
    path = None
    error = "log capture disabled in tests"
    boot = None
    dropped = 0
    finished = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def tail(self, n=40):
        return []


@pytest.fixture(autouse=True)
def _no_pod_log_network(monkeypatch, tmp_path):
    """flash_dut/erase_dut capture the pod's debug log by default. Tests that do
    not exercise that must not open sockets to a pod or write into the user's
    cache directory."""
    from pod.client import Pod
    monkeypatch.setenv("ANNEALAGE_POD_LOG_DIR", str(tmp_path / "pod-logs"))
    monkeypatch.setattr(Pod, "log_capture",
                        lambda self, label=None, **kw: _InertLogCapture())
