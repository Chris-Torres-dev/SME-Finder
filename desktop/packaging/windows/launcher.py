from __future__ import annotations

import ctypes
import getpass
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Callable
from urllib.error import URLError
from urllib.request import urlopen
import webbrowser

import psutil

import desktop_config
import desktop_quit
from versioning import VersionError, product_version


PRODUCT_NAME = "Subject Matter Expert"
LOOPBACK_ADDRESS = "127.0.0.1"
HEALTH_PATH = "/_stcore/health"
STARTUP_TIMEOUT_SECONDS = 45.0
POLL_INTERVAL_SECONDS = 0.2
MAX_PORT_RETRIES = 3
GRACEFUL_SHUTDOWN_SECONDS = 8.0
TERMINATE_SECONDS = 4.0
KILL_SECONDS = 2.0
ERROR_ALREADY_EXISTS = 183
ENTRY_SOURCE = "import app\napp.main()\n"


class LauncherError(RuntimeError):
    pass


class ListenerInspectionError(LauncherError):
    """Windows did not expose enough information to verify socket ownership."""


def select_available_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        exclusive_address_use = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive_address_use is not None:
            probe.setsockopt(socket.SOL_SOCKET, exclusive_address_use, 1)
        probe.bind((LOOPBACK_ADDRESS, 0))
        return int(probe.getsockname()[1])


def validate_port(port: int) -> int:
    port = int(port)
    if not 1 <= port <= 65535:
        raise LauncherError("The selected local port is invalid.")
    if port == 8501:
        raise LauncherError("The default development port cannot be used in packaged mode.")
    return port


def streamlit_options(port: int) -> dict[str, object]:
    port = validate_port(port)
    return {
        "server.address": LOOPBACK_ADDRESS,
        "server.port": port,
        "browser.serverAddress": LOOPBACK_ADDRESS,
        "browser.serverPort": port,
        "server.headless": True,
        "server.fileWatcherType": "none",
        "server.runOnSave": False,
        "server.enableCORS": True,
        "server.enableXsrfProtection": True,
        "browser.gatherUsageStats": False,
        "client.showErrorDetails": "none",
        "global.developmentMode": False,
    }


def health_url(port: int) -> str:
    return f"http://{LOOPBACK_ADDRESS}:{validate_port(port)}{HEALTH_PATH}"


def app_url(port: int) -> str:
    return f"http://{LOOPBACK_ADDRESS}:{validate_port(port)}"


def health_responds(
    port: int,
    *,
    opener: Callable[..., object] = urlopen,
) -> bool:
    try:
        with opener(health_url(port), timeout=1.0) as response:
            return int(getattr(response, "status", 0)) == 200
    except (OSError, URLError, TimeoutError, ValueError):
        return False


def wait_for_ready(
    process: subprocess.Popen[bytes] | psutil.Process,
    port: int,
    timeout: float = STARTUP_TIMEOUT_SECONDS,
    *,
    ready: Callable[[int], bool] = health_responds,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        if process.poll() is not None if hasattr(process, "poll") else not process.is_running():
            raise LauncherError("The local server exited before it became ready.")
        if ready(port):
            return True
        sleep(POLL_INTERVAL_SECONDS)
    return False


def runtime_paths() -> tuple[Path, Path, Path, Path, Path]:
    root = desktop_config.appdata_root()
    runtime = root / "Runtime"
    logs = root / "Logs"
    runtime.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    return runtime, logs, runtime / "instance.json", runtime / "shutdown.request", runtime / "shutdown.token"


def write_shutdown_token(path: Path, token: str) -> None:
    if len(token) < desktop_quit.MINIMUM_TOKEN_LENGTH:
        raise LauncherError("The local shutdown authorization could not be secured.")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(descriptor, (token + "\n").encode("ascii"))
    finally:
        os.close(descriptor)


def create_runtime_entry(runtime: Path) -> Path:
    if not runtime.is_dir():
        raise LauncherError("The application runtime directory is unavailable.")
    entry = runtime / "streamlit_entry.py"
    entry.write_text(ENTRY_SOURCE, encoding="utf-8", newline="\n")
    return entry


def configure_logging(log_directory: Path) -> tuple[logging.Logger, Path]:
    log_path = log_directory / "launcher.log"
    logger = logging.getLogger("sme_finder.launcher")
    logger.handlers.clear()
    logger.setLevel(logging.INFO)
    handler = RotatingFileHandler(log_path, maxBytes=512_000, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.propagate = False
    return logger, log_path


def _user_mutex_name() -> str:
    identity = f"{os.getenv('USERDOMAIN', '')}\\{getpass.getuser()}".casefold().encode("utf-8")
    suffix = hashlib.sha256(identity).hexdigest()[:16]
    return f"Local\\SMEFinder-{suffix}"


class SingleInstanceMutex:
    def __init__(self) -> None:
        self.handle: int | None = None
        self.already_exists = False

    def acquire(self) -> bool:
        if os.name != "nt":
            return True
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        handle = kernel32.CreateMutexW(None, False, _user_mutex_name())
        if not handle:
            raise LauncherError("The single-instance guard could not be created.")
        self.handle = int(handle)
        self.already_exists = int(kernel32.GetLastError()) == ERROR_ALREADY_EXISTS
        return not self.already_exists

    def close(self) -> None:
        if self.handle and os.name == "nt":
            ctypes.windll.kernel32.CloseHandle(self.handle)
        self.handle = None


def write_instance_state(path: Path, process_root_pid: int, server_pid: int, port: int) -> None:
    payload = {
        "launcher_pid": os.getpid(),
        "process_root_pid": int(process_root_pid),
        "server_pid": int(server_pid),
        "port": validate_port(port),
        "version": product_version(),
    }
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    temporary.replace(path)


def read_instance_state(path: Path) -> dict[str, int] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        state = {
            "launcher_pid": int(payload["launcher_pid"]),
            "process_root_pid": int(payload["process_root_pid"]),
            "server_pid": int(payload["server_pid"]),
            "port": validate_port(int(payload["port"])),
        }
    except (OSError, KeyError, ValueError, TypeError, json.JSONDecodeError, AttributeError, LauncherError):
        return None
    return state if all(state[key] > 0 for key in ("launcher_pid", "process_root_pid", "server_pid")) else None


def process_matches_runtime(process: psutil.Process) -> bool:
    try:
        command = [part.casefold() for part in process.cmdline()]
        executable = Path(process.exe()).name.casefold()
    except (psutil.Error, OSError):
        return False
    if getattr(sys, "frozen", False):
        return executable == Path(sys.executable).name.casefold() and "--server" in command
    return "--server" in command and Path(__file__).name.casefold() in {Path(part).name.casefold() for part in command}


def listener_addresses(pid: int, port: int) -> set[str]:
    addresses: set[str] = set()
    try:
        connections = psutil.net_connections(kind="tcp")
    except (OSError, RuntimeError, psutil.Error) as exc:
        raise ListenerInspectionError("Could not verify the local server listener.") from exc
    for connection in connections:
        if connection.pid == pid and connection.status == psutil.CONN_LISTEN and connection.laddr.port == port:
            addresses.add(str(connection.laddr.ip))
    return addresses


def loopback_listener_is_exclusive(pid: int, port: int) -> bool:
    return listener_addresses(pid, port) == {LOOPBACK_ADDRESS}


def find_server_process(process_root_pid: int, port: int) -> psutil.Process | None:
    try:
        root = psutil.Process(process_root_pid)
        candidates = [root, *root.children(recursive=True)]
    except psutil.Error:
        return None
    matches = [process for process in candidates if loopback_listener_is_exclusive(process.pid, port)]
    return matches[0] if len(matches) == 1 else None


def verified_instance(path: Path) -> tuple[psutil.Process, int] | None:
    state = read_instance_state(path)
    if state is None:
        return None
    try:
        process = psutil.Process(state["server_pid"])
        process_root = psutil.Process(state["process_root_pid"])
    except psutil.Error:
        return None
    port = state["port"]
    if not process_matches_runtime(process):
        return None
    if process.pid != process_root.pid:
        try:
            if process.pid not in {child.pid for child in process_root.children(recursive=True)}:
                return None
        except psutil.Error:
            return None
    if not loopback_listener_is_exclusive(process.pid, port) or not health_responds(port):
        return None
    return process, port


def open_existing_instance(state_path: Path) -> bool:
    existing = verified_instance(state_path)
    if existing is None:
        state_path.unlink(missing_ok=True)
        return False
    _process, port = existing
    return bool(webbrowser.open(app_url(port), new=2))


def show_safe_error(category: str, log_path: Path | None = None) -> None:
    message = f"{PRODUCT_NAME} could not start ({category})."
    if log_path is not None:
        message += f"\n\nDiagnostic log: {log_path}"
    message += "\n\nNo credential values were displayed."
    if os.name == "nt":
        ctypes.windll.user32.MessageBoxW(None, message, PRODUCT_NAME, 0x10)
    else:
        print(message, file=sys.stderr)


def server_command(port: int, entry_path: Path) -> list[str]:
    arguments = ["--server", str(validate_port(port)), str(entry_path)]
    if getattr(sys, "frozen", False):
        return [sys.executable, *arguments]
    return [sys.executable, str(Path(__file__).resolve()), *arguments]


def start_server(port: int, entry_path: Path, diagnostic_log: Path) -> subprocess.Popen[bytes]:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with diagnostic_log.open("ab", buffering=0) as diagnostic:
        return subprocess.Popen(
            server_command(port, entry_path),
            stdin=subprocess.DEVNULL,
            stdout=diagnostic,
            stderr=subprocess.STDOUT,
            shell=False,
            creationflags=creationflags,
            close_fds=True,
        )


def run_server_mode(port: int, entry_path: Path) -> int:
    options = streamlit_options(port)
    from streamlit import config
    from streamlit.web import bootstrap

    # bootstrap.run installs watchers but does not initially apply flag_options.
    # Load them explicitly and verify the security boundary before server start.
    bootstrap.load_config_options(options)
    if config.get_option("server.address") != LOOPBACK_ADDRESS:
        raise LauncherError("The local server address could not be secured.")
    if int(config.get_option("server.port")) != port:
        raise LauncherError("The selected local port could not be applied.")

    state_path, shutdown_path, token_path = desktop_quit.shutdown_runtime_paths()

    def stop_when_requested() -> None:
        while True:
            state = desktop_quit.read_instance_payload(state_path)
            if state is not None and desktop_quit.request_is_authorized(shutdown_path, token_path, state):
                os.kill(os.getpid(), signal.SIGTERM)
                return
            time.sleep(POLL_INTERVAL_SECONDS)

    threading.Thread(target=stop_when_requested, daemon=True).start()
    bootstrap.run(str(entry_path), False, [], options)
    return 0


def wait_for_process_exit(process: psutil.Process, timeout: float) -> bool:
    try:
        process.wait(timeout=max(0.0, timeout))
        return True
    except psutil.TimeoutExpired:
        return False
    except psutil.NoSuchProcess:
        return True


def stop_owned_process_tree(
    process_root: psutil.Process,
    server_process: psutil.Process,
    port: int,
    *,
    graceful_timeout: float = GRACEFUL_SHUTDOWN_SECONDS,
    terminate_timeout: float = TERMINATE_SECONDS,
    kill_timeout: float = KILL_SECONDS,
) -> bool:
    if wait_for_process_exit(server_process, graceful_timeout):
        wait_for_process_exit(process_root, terminate_timeout)
        return not process_root.is_running() and not listener_addresses(server_process.pid, port)
    try:
        owned = [*process_root.children(recursive=True), process_root]
    except psutil.NoSuchProcess:
        owned = [server_process] if server_process.is_running() else []
    if server_process.is_running() and server_process.pid not in {target.pid for target in owned}:
        owned.insert(0, server_process)
    for target in owned:
        try:
            target.terminate()
        except psutil.NoSuchProcess:
            pass
    _gone, alive = psutil.wait_procs(owned, timeout=max(0.0, terminate_timeout))
    for target in alive:
        try:
            target.kill()
        except psutil.NoSuchProcess:
            pass
    _gone, alive = psutil.wait_procs(alive, timeout=max(0.0, kill_timeout))
    return not alive and not listener_addresses(server_process.pid, port)


def request_shutdown(
    state_path: Path,
    shutdown_path: Path,
    token_path: Path,
    *,
    timeout: float = 16.0,
) -> bool:
    existing = verified_instance(state_path)
    if existing is None:
        return True
    process, port = existing
    if not desktop_quit.write_shutdown_request(
        state_path=state_path,
        request_path=shutdown_path,
        token_path=token_path,
    ):
        return False
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        if not process.is_running() and not listener_addresses(process.pid, port):
            return True
        time.sleep(POLL_INTERVAL_SECONDS)
    return False


def launch_ready_server(
    entry_path: Path, state_path: Path, diagnostic_log: Path, logger: logging.Logger
) -> tuple[subprocess.Popen[bytes], psutil.Process, int]:
    for attempt in range(1, MAX_PORT_RETRIES + 1):
        port = select_available_port()
        if port == 8501:
            continue
        child = start_server(port, entry_path, diagnostic_log)
        accepted = False
        try:
            if wait_for_ready(child, port):
                server_process = find_server_process(child.pid, port)
                if server_process is not None:
                    write_instance_state(state_path, child.pid, server_process.pid, port)
                    logger.info(
                        "server_ready process_root_pid=%d server_pid=%d port=%d address=%s",
                        child.pid,
                        server_process.pid,
                        port,
                        LOOPBACK_ADDRESS,
                    )
                    accepted = True
                    return child, server_process, port
            logger.error("startup_category=readiness_timeout attempt=%d", attempt)
        except ListenerInspectionError:
            raise
        except LauncherError:
            logger.error("startup_category=early_server_exit attempt=%d", attempt)
        finally:
            # The outer launcher only receives the process after verification.
            # Always reap a failed attempt through the handle we created.
            if not accepted:
                if child.poll() is None:
                    try:
                        child.terminate()
                        child.wait(timeout=TERMINATE_SECONDS)
                    except (OSError, subprocess.TimeoutExpired):
                        if child.poll() is None:
                            child.kill()
                            child.wait(timeout=KILL_SECONDS)
                state_path.unlink(missing_ok=True)
    raise LauncherError("The local server could not bind securely after three attempts.")


def run() -> int:
    os.environ[desktop_config.PACKAGED_ENV] = "1"
    desktop_config.clear_server_secrets()
    runtime, logs, state_path, shutdown_path, token_path = runtime_paths()
    logger, log_path = configure_logging(logs)
    if len(sys.argv) == 4 and sys.argv[1] == "--server":
        return run_server_mode(validate_port(int(sys.argv[2])), Path(sys.argv[3]))
    if sys.argv[1:] == ["--shutdown"]:
        return 0 if request_shutdown(state_path, shutdown_path, token_path) else 3

    mutex = SingleInstanceMutex()
    entry_path: Path | None = None
    child: subprocess.Popen[bytes] | None = None
    owns_state = False
    owns_token = False
    try:
        logger.info("launcher_start version=%s", product_version())
        if not mutex.acquire():
            if open_existing_instance(state_path):
                logger.info("duplicate_launch=open_existing")
                return 0
            logger.error("startup_category=duplicate_instance_unavailable")
            show_safe_error("another instance is starting", log_path)
            return 2
        entry_path = create_runtime_entry(runtime)
        shutdown_path.unlink(missing_ok=True)
        shutdown_path.with_suffix(".tmp").unlink(missing_ok=True)
        token_path.unlink(missing_ok=True)
        write_shutdown_token(token_path, secrets.token_urlsafe(32))
        owns_token = True
        child, server_process, port = launch_ready_server(entry_path, state_path, logs / "server.log", logger)
        owns_state = True
        opened = webbrowser.open(app_url(port), new=2)
        logger.info("browser_open_result=%s port=%d", "success" if opened else "manual_url_required", port)
        while child.poll() is None:
            if shutdown_path.exists():
                expected_state = {
                    "launcher_pid": os.getpid(),
                    "process_root_pid": child.pid,
                    "server_pid": server_process.pid,
                    "port": port,
                    "version": product_version(),
                }
                if desktop_quit.request_is_authorized(shutdown_path, token_path, expected_state):
                    logger.info("shutdown=requested server_pid=%d", server_process.pid)
                    stopped = stop_owned_process_tree(psutil.Process(child.pid), server_process, port)
                    logger.info("shutdown_result=%s", "verified" if stopped else "failed")
                    return 0 if stopped else 3
                logger.warning("shutdown_request=rejected")
                shutdown_path.unlink(missing_ok=True)
            time.sleep(POLL_INTERVAL_SECONDS)
        return child.returncode or 0
    except ListenerInspectionError:
        logger.error("startup_category=listener_inspection_unavailable")
        show_safe_error("Windows could not verify the local server. Check your network access policy", log_path)
        return 1
    except (LauncherError, VersionError, desktop_config.DesktopConfigError, ValueError) as exc:
        logger.error("startup_category=configuration_or_runtime exception_type=%s", type(exc).__name__)
        show_safe_error("configuration or runtime error", log_path)
        return 1
    except Exception as exc:
        logger.error("startup_category=unexpected exception_type=%s", type(exc).__name__)
        show_safe_error("unexpected startup error", log_path)
        return 1
    finally:
        if child is not None and child.poll() is None:
            try:
                child.kill()
                child.wait(timeout=KILL_SECONDS)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if owns_state:
            state_path.unlink(missing_ok=True)
            shutdown_path.unlink(missing_ok=True)
            shutdown_path.with_suffix(".tmp").unlink(missing_ok=True)
        if owns_token:
            token_path.unlink(missing_ok=True)
        if entry_path is not None:
            entry_path.unlink(missing_ok=True)
        mutex.close()


if __name__ == "__main__":
    raise SystemExit(run())
