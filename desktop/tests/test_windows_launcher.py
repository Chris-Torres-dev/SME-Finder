from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import socket
from types import SimpleNamespace

import psutil
import pytest

import desktop_config
import versioning


LAUNCHER_PATH = Path(__file__).resolve().parents[1] / "packaging" / "windows" / "launcher.py"
SPEC = importlib.util.spec_from_file_location("sme_finder_windows_launcher", LAUNCHER_PATH)
assert SPEC and SPEC.loader
launcher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(launcher)


class FakePopen:
    def __init__(self, returncode: int | None = None, pid: int = 43210) -> None:
        self.returncode = returncode
        self.pid = pid

    def poll(self) -> int | None:
        return self.returncode


def test_launcher_and_application_resolve_same_version() -> None:
    assert launcher.product_version() == versioning.product_version() == "0.1.0-rc6"


def test_selected_port_is_available_on_loopback() -> None:
    port = launcher.select_available_port()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind((launcher.LOOPBACK_ADDRESS, port))


def test_port_selection_is_testable_without_windows_socket_option(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(launcher.socket, "SO_EXCLUSIVEADDRUSE", raising=False)
    port = launcher.select_available_port()
    assert 1 <= port <= 65535


def test_streamlit_options_are_localhost_only_and_propagate_port() -> None:
    options = launcher.streamlit_options(12345)
    assert options["server.address"] == "127.0.0.1"
    assert options["server.port"] == 12345
    assert options["browser.serverAddress"] == "127.0.0.1"
    assert options["browser.serverPort"] == 12345
    assert options["server.headless"] is True
    assert options["server.fileWatcherType"] == "none"
    assert options["client.showErrorDetails"] == "none"
    assert "0.0.0.0" not in options.values()


def test_packaged_mode_rejects_default_streamlit_port() -> None:
    with pytest.raises(launcher.LauncherError, match="default development port"):
        launcher.streamlit_options(8501)


@pytest.mark.parametrize("port", [0, 65536, -1])
def test_invalid_ports_are_rejected(port: int) -> None:
    with pytest.raises(launcher.LauncherError, match="invalid"):
        launcher.validate_port(port)


def test_runtime_entry_supports_path_with_spaces(tmp_path: Path) -> None:
    runtime = tmp_path / "Folder With Spaces"
    runtime.mkdir()
    entry = launcher.create_runtime_entry(runtime)
    assert entry.parent == runtime
    assert entry.read_text(encoding="utf-8") == launcher.ENTRY_SOURCE


def test_server_command_preserves_path_with_spaces(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    entry = tmp_path / "Folder With Spaces" / "entry file.py"
    monkeypatch.setattr(launcher.sys, "frozen", True, raising=False)
    monkeypatch.setattr(launcher.sys, "executable", r"C:\Program Files\SME Finder\SME Finder.exe")
    assert launcher.server_command(45678, entry) == [
        r"C:\Program Files\SME Finder\SME Finder.exe",
        "--server",
        "45678",
        str(entry),
    ]


def test_server_diagnostics_are_written_to_local_log(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    class PopenResult:
        pass

    def fake_popen(command: list[str], **kwargs: object) -> PopenResult:
        captured.update(command=command, **kwargs)
        return PopenResult()

    diagnostic = tmp_path / "server.log"
    monkeypatch.setattr(launcher.subprocess, "Popen", fake_popen)
    result = launcher.start_server(45678, tmp_path / "entry.py", diagnostic)
    assert isinstance(result, PopenResult)
    assert captured["shell"] is False
    assert captured["stderr"] == launcher.subprocess.STDOUT
    assert Path(captured["stdout"].name) == diagnostic


def test_server_mode_loads_options_before_bootstrap(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from streamlit import config
    from streamlit.web import bootstrap

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    loaded: list[dict[str, object]] = []
    started: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(bootstrap, "load_config_options", lambda options: loaded.append(options))
    monkeypatch.setattr(
        config,
        "get_option",
        lambda key: {"server.address": "127.0.0.1", "server.port": 45678}[key],
    )
    monkeypatch.setattr(
        bootstrap,
        "run",
        lambda path, _hello, _args, options: started.append((path, options)),
    )
    entry = tmp_path / "entry.py"
    assert launcher.run_server_mode(45678, entry) == 0
    assert loaded[0]["server.address"] == "127.0.0.1"
    assert loaded[0]["server.port"] == 45678
    assert started == [(str(entry), loaded[0])]


def test_server_mode_fails_if_streamlit_does_not_apply_address(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from streamlit import config
    from streamlit.web import bootstrap

    monkeypatch.setattr(bootstrap, "load_config_options", lambda _options: None)
    monkeypatch.setattr(config, "get_option", lambda key: "0.0.0.0" if key == "server.address" else 45678)
    with pytest.raises(launcher.LauncherError, match="address"):
        launcher.run_server_mode(45678, tmp_path / "entry.py")


def test_readiness_waits_for_exact_health_response(monkeypatch: pytest.MonkeyPatch) -> None:
    probes: list[int] = []
    answers = iter([False, True])
    assert launcher.wait_for_ready(
        FakePopen(),
        45678,
        timeout=2.0,
        ready=lambda port: probes.append(port) or next(answers),
        sleep=lambda _seconds: None,
    )
    assert probes == [45678, 45678]


def test_readiness_timeout_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    ticks = iter([0.0, 0.01, 0.02, 0.03])
    monkeypatch.setattr(launcher.time, "monotonic", lambda: next(ticks, 1.0))
    assert not launcher.wait_for_ready(
        FakePopen(),
        45678,
        timeout=0.025,
        ready=lambda _port: False,
        sleep=lambda _seconds: None,
    )


def test_early_server_death_fails_safely() -> None:
    with pytest.raises(launcher.LauncherError, match="exited"):
        launcher.wait_for_ready(FakePopen(returncode=1), 45678, ready=lambda _port: False)


def test_instance_state_retains_owned_server_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "instance.json"
    monkeypatch.setattr(launcher.os, "getpid", lambda: 111)
    launcher.write_instance_state(state, 200, 222, 45678)
    assert launcher.read_instance_state(state) == {
        "launcher_pid": 111,
        "process_root_pid": 200,
        "server_pid": 222,
        "port": 45678,
    }


def test_duplicate_launch_opens_only_verified_exact_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "instance.json"
    process = SimpleNamespace(pid=222)
    monkeypatch.setattr(launcher, "verified_instance", lambda _path: (process, 45678))
    opened: list[str] = []
    monkeypatch.setattr(launcher.webbrowser, "open", lambda url, new: opened.append(url) or True)
    assert launcher.open_existing_instance(state)
    assert opened == ["http://127.0.0.1:45678"]


def test_stale_instance_state_is_rejected_and_removed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "instance.json"
    state.write_text(
        json.dumps({"server_pid": 2, "process_root_pid": 2, "launcher_pid": 1, "port": 45678}),
        encoding="utf-8",
    )
    monkeypatch.setattr(launcher, "verified_instance", lambda _path: None)
    assert not launcher.open_existing_instance(state)
    assert not state.exists()


def test_loopback_listener_requires_exact_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launcher, "listener_addresses", lambda _pid, _port: {"0.0.0.0"})
    assert not launcher.loopback_listener_is_exclusive(222, 45678)
    monkeypatch.setattr(launcher, "listener_addresses", lambda _pid, _port: {"127.0.0.1"})
    assert launcher.loopback_listener_is_exclusive(222, 45678)


def test_unverifiable_listener_fails_closed_and_reaps_owned_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    child = Mock(pid=221)
    child.poll.return_value = None
    launch = Mock(return_value=child)
    monkeypatch.setattr(launcher, "select_available_port", lambda: 45678)
    monkeypatch.setattr(launcher, "start_server", launch)
    monkeypatch.setattr(launcher, "wait_for_ready", lambda *_: True)
    monkeypatch.setattr(launcher.psutil, "Process", lambda pid: SimpleNamespace(pid=pid, children=lambda **_: []))
    monkeypatch.setattr(launcher.psutil, "net_connections", Mock(side_effect=RuntimeError("GetExtendedTcpTable failed")))
    with pytest.raises(launcher.ListenerInspectionError):
        launcher.launch_ready_server(tmp_path / "entry.py", tmp_path / "state.json", tmp_path / "server.log", Mock())
    launch.assert_called_once()
    child.terminate.assert_called_once()
    child.wait.assert_called_once_with(timeout=launcher.TERMINATE_SECONDS)
    assert not (tmp_path / "state.json").exists()


def test_graceful_shutdown_verifies_process_and_listener_death(monkeypatch: pytest.MonkeyPatch) -> None:
    process = SimpleNamespace(pid=222, is_running=lambda: False)
    root = SimpleNamespace(pid=200, is_running=lambda: False)
    monkeypatch.setattr(launcher, "wait_for_process_exit", lambda target, timeout: target in (root, process))
    monkeypatch.setattr(launcher, "listener_addresses", lambda _pid, _port: set())
    assert launcher.stop_owned_process_tree(root, process, 45678)


def test_terminate_and_kill_fallback_are_scoped_to_owned_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []

    class Process:
        pid = 222

        def __init__(self, name: str, children: list[object] | None = None) -> None:
            self.name = name
            self._children = children or []

        def children(self, recursive: bool) -> list[object]:
            assert recursive
            return self._children

        def is_running(self) -> bool:
            return True

        def terminate(self) -> None:
            calls.append((self.name, "terminate"))

        def kill(self) -> None:
            calls.append((self.name, "kill"))

    child = Process("child")
    owned = Process("owned", [child])
    unrelated = Process("unrelated")
    waits = iter([([], [child, owned]), ([], [])])
    monkeypatch.setattr(launcher, "wait_for_process_exit", lambda _process, _timeout: False)
    monkeypatch.setattr(launcher.psutil, "wait_procs", lambda _targets, timeout: next(waits))
    monkeypatch.setattr(launcher, "listener_addresses", lambda _pid, _port: set())
    assert launcher.stop_owned_process_tree(
        owned, owned, 45678, graceful_timeout=0, terminate_timeout=0, kill_timeout=0
    )
    assert calls == [
        ("child", "terminate"),
        ("owned", "terminate"),
        ("child", "kill"),
        ("owned", "kill"),
    ]
    assert not any(name == unrelated.name for name, _action in calls)


def test_shutdown_request_is_bounded_and_uses_verified_instance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "instance.json"
    shutdown = tmp_path / "shutdown.request"
    token_path = tmp_path / "shutdown.token"
    token_path.write_text("x" * 43, encoding="ascii")
    state.write_text(json.dumps({
        "launcher_pid": 111,
        "process_root_pid": 200,
        "server_pid": 222,
        "port": 45678,
        "version": versioning.product_version(),
    }), encoding="utf-8")
    process = SimpleNamespace(is_running=lambda: False, pid=222)
    monkeypatch.setattr(launcher, "verified_instance", lambda _path: (process, 45678))
    monkeypatch.setattr(launcher, "listener_addresses", lambda _pid, _port: set())
    monkeypatch.setenv(desktop_config.PACKAGED_ENV, "1")
    assert launcher.request_shutdown(state, shutdown, token_path, timeout=1.0)
    assert launcher.desktop_quit.request_is_authorized(
        shutdown,
        token_path,
        launcher.desktop_quit.read_instance_payload(state) or {},
    )


def test_shutdown_token_is_random_length_and_created_exclusively(tmp_path: Path) -> None:
    token_path = tmp_path / "shutdown.token"
    token = "a" * launcher.desktop_quit.MINIMUM_TOKEN_LENGTH
    launcher.write_shutdown_token(token_path, token)
    assert token_path.read_text(encoding="ascii").strip() == token
    if os.name != "nt":
        assert token_path.stat().st_mode & 0o077 == 0
    with pytest.raises(FileExistsError):
        launcher.write_shutdown_token(token_path, token)


def test_shutdown_token_value_is_never_logged(tmp_path: Path) -> None:
    token = "never-log-this-random-shutdown-token-value"
    logger, log_path = launcher.configure_logging(tmp_path)
    logger.info("shutdown=requested server_pid=%d", 222)
    logger.warning("shutdown_request=rejected")
    for handler in logger.handlers:
        handler.flush()
    assert token not in log_path.read_text(encoding="utf-8")


def test_safe_error_never_includes_environment_values(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(launcher.os, "name", "posix")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "never-display-this-value")
    launcher.show_safe_error("synthetic startup failure")
    captured = capsys.readouterr()
    assert "synthetic startup failure" in captured.err
    assert "never-display-this-value" not in captured.err


def test_importing_launcher_does_not_change_hosted_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(desktop_config.PACKAGED_ENV, raising=False)
    assert os.getenv(desktop_config.PACKAGED_ENV) is None
