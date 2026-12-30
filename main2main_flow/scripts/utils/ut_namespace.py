"""pytest plugin: keep the ascend repo's top-level namespace packages ahead
of same-named regular packages in a vllm checkout sharing sys.path.

The UT batch runs with ``PYTHONPATH=<ascend>:<vllm>`` so two vllm versions
can be tested from checkouts.  vllm's ``examples/`` is a REGULAR package
(has ``__init__.py``) while ascend's is a namespace package, and Python
prefers regular packages over namespace packages regardless of path order —
so ``import examples.disaggregated_prefill_v1`` resolves into the vllm
checkout and fails collection (run 31563761175 batch exit=2; the test
passes in real CI where vllm is installed and has no ``examples/`` on
sys.path).

Pre-registering the ascend directories as namespace packages in
``sys.modules`` makes them win, matching the installed-vllm behavior.

The plugin also carries the LOG HANDLER GUARD: vllm-ascend's logging
installs a ``FileHandler`` (``delay=True``) under the process log dir, and
a test that points that dir at its own temporary directory leaves the
handler behind after teardown.  The first later test that logs then dies
opening a file in a directory that no longer exists — run 48709591650:
148 ``FileNotFoundError`` nodes on BOTH lanes (the main lane's copies were
absorbed by the per-run baseline, the release lane's were not, and the gate
lost its PR).  Re-creating the directory at open time fixes the class
without touching the tests.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
import os
import sys
import types


def _register_ascend_top_level_packages() -> None:
    ascend_root = sys.path[0] if sys.path else None
    if not ascend_root or not os.path.isdir(ascend_root):
        return
    for name in sorted(os.listdir(ascend_root)):
        if name.startswith(".") or name in sys.modules:
            continue
        ascend_dir = os.path.join(ascend_root, name)
        if not os.path.isdir(ascend_dir):
            continue
        if os.path.isfile(os.path.join(ascend_dir, "__init__.py")):
            continue  # regular package in ascend already wins by path order
        # ascend has a namespace dir; check whether a later sys.path entry
        # shadows it with a regular package (e.g. vllm's examples/).
        for entry in sys.path[1:]:
            if not entry:
                continue
            other = os.path.join(entry, name)
            if os.path.isfile(os.path.join(other, "__init__.py")):
                pkg = types.ModuleType(name)
                pkg.__path__ = [ascend_dir]
                sys.modules[name] = pkg
                break


def _install_log_handler_guard() -> None:
    """Re-create a FileHandler's log directory when it has been deleted.

    ``logging.FileHandler(delay=True)`` opens its file on the first record.
    A test that redirects the vllm-ascend log dir to its own
    ``tempfile.mkdtemp`` leaves the handler attached to the logger after
    teardown, so the next test that logs raises ``FileNotFoundError`` from
    ``_open`` (it is not routed through ``handleError``: ``FileHandler.emit``
    calls ``_open`` before ``StreamHandler.emit``'s try block).  Re-creating
    the directory keeps the log where the handler expects it and is a no-op
    for the normal case — a few ``stat`` calls per lazy open, not per test.

    Idempotent: the batch is one process, and ``pytest_configure`` runs once,
    but tests/fixtures may import the plugin directly.
    ``MAIN2MAIN_UT_LOG_GUARD=0`` disables it.
    """
    if os.environ.get("MAIN2MAIN_UT_LOG_GUARD", "1").lower() in (
            "0", "false", "no", "off"):
        return
    original = logging.FileHandler._open
    if getattr(original, "_main2main_ut_guard", False):
        return

    def _open(handler):  # logging's own signature: one positional arg
        directory = os.path.dirname(
            getattr(handler, "baseFilename", "") or "")
        if directory and not os.path.isdir(directory):
            try:
                os.makedirs(directory, exist_ok=True)
            except OSError:
                pass  # fall through: surface the original FileNotFoundError
        return original(handler)

    _open._main2main_ut_guard = True
    logging.FileHandler._open = _open


class _WorkerEvidence:
    """The xdist controller does not collect tests or import either package."""

    def __init__(self):
        self.ids = None
        self.imports = {}
        self.problem = ""

    def pytest_xdist_node_collection_finished(self, node, ids):
        if self.ids is None:
            self.ids = list(ids)
        elif self.ids != list(ids):
            self.problem = "workers collected different tests"

    def pytest_testnodedown(self, node, error):
        info = getattr(node, "workeroutput", {}).get("main2main_imports")
        if error or not info:
            self.problem = f"missing import evidence from {node.gateway.id}: {error}"
            return
        self.imports[node.gateway.id] = info

    def summary(self):
        info = dict(next(iter(self.imports.values()), {}))
        if not self.ids or any(x != info for x in self.imports.values()):
            self.problem = "missing collection or inconsistent worker imports"
        if self.problem:
            info["import_error"] = self.problem
        info["workers"] = len(self.imports)
        return info


def pytest_configure(config) -> None:
    _register_ascend_top_level_packages()
    _install_log_handler_guard()
    if not os.environ.get("MAIN2MAIN_UT_LANE_REPORT"):
        return
    if hasattr(config, "workerinput"):
        # Some Store tests cache the RPC base after monkeypatch teardown.
        # The fallback must still be private to this worker.
        root = Path(os.environ["MAIN2MAIN_UT_RPC_ROOT"])
        rpc = root / config.workerinput["workerid"]
        rpc.mkdir()
        os.environ["VLLM_RPC_BASE_PATH"] = str(rpc)
    elif config.getoption("numprocesses", default=0):
        config._m2m_workers = _WorkerEvidence()
        config.pluginmanager.register(config._m2m_workers)


def pytest_collection_finish(session):
    """Capture imports in the actual pytest process, after CPU conftest setup."""
    if not os.environ.get("MAIN2MAIN_UT_LANE_REPORT") or hasattr(session.config, "_m2m_workers"):
        return
    info = session._m2m_imports = {}
    try:
        import vllm
        import vllm_ascend
        info.update(vllm_file=str(Path(vllm.__file__).resolve()),
                    plugin_file=str(Path(vllm_ascend.__file__).resolve()),
                    version=str(vllm.__version__), override=os.getenv("VLLM_VERSION", ""))
    except Exception as exc:
        info["import_error"] = f"{type(exc).__name__}: {exc}"
    if hasattr(session.config, "workeroutput"):
        session.config.workeroutput["main2main_imports"] = info


def pytest_sessionfinish(session, exitstatus):
    path = os.getenv("MAIN2MAIN_UT_LANE_REPORT")
    if not path or hasattr(session.config, "workerinput"):
        return
    workers = getattr(session.config, "_m2m_workers", None)
    info = workers.summary() if workers else getattr(session, "_m2m_imports", {})
    ids = (workers.ids or []) if workers else [item.nodeid for item in session.items]
    info["collected"] = len(ids)
    stats = session.config.pluginmanager.get_plugin("terminalreporter").stats
    info.update({key: len(stats.get(key, [])) for key in
                 ("passed", "failed", "skipped", "error", "deselected", "xfailed", "xpassed")})
    # The terminal summary truncates long messages. Preserve the actual exception
    # for comparisons against the same node on the original plugin.
    info["errors"] = {
        r.nodeid: str(getattr(getattr(r.longrepr, "reprcrash", None), "message", r.longrepr))
        for key in ("failed", "error") for r in stats.get(key, [])
    }
    info["not_run"] = sorted(set(ids) -
                             {r.nodeid for key in ("passed", "failed", "skipped", "error", "xfailed", "xpassed")
                              for r in stats.get(key, [])})
    Path(path).write_text(json.dumps(info), encoding="utf8")
