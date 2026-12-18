from __future__ import annotations

import asyncio
import json
import math
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import wave
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import psutil
import pytest
from aiohttp import ClientSession
from PySide6.QtCore import QCoreApplication, QEvent

import mediaflow.service.client as service_client_module
import mediaflow.service.desktop_application_proxy as desktop_application_module
import mediaflow.service.discovery as service_discovery_module
import mediaflow.service.remote_project as desktop_proxy_module
from mediaflow.application.asset_task_handlers import AssetTaskHandlers
from mediaflow.composition import EditorApplication
from mediaflow.desktop.controllers.controller_hub import EditorControllers
from mediaflow.domain.collaboration import ActorIdentity, ProjectChangeEvent
from mediaflow.domain.enums import TrackKind, TransitionKind
from mediaflow.domain.project import ProjectProfile
from mediaflow.domain.settings import DesktopSettings, ServiceSettings
from mediaflow.domain.subtitles import SubtitleSegment
from mediaflow.domain.task_commands import ImportAssetCommand
from mediaflow.infrastructure.project_lock import ProcessFileLock
from mediaflow.infrastructure.project_operation_repository import (
    ProjectOperationRepository,
)
from mediaflow.infrastructure.project_repository import ProjectRepository
from mediaflow.infrastructure.runtime_context import RuntimeContext
from mediaflow.operation_cancellation import OperationCancelled
from mediaflow.service.client import (
    EditorServiceClient,
    EditorServiceRpcError,
    call_sync,
    execute_sync,
    shutdown_sync_service,
)
from mediaflow.service.codec import decode_transport, encode_transport
from mediaflow.service.desktop_application_proxy import DesktopEditorApplication
from mediaflow.service.discovery import ServiceDiscovery, ServicePaths
from mediaflow.service.execution import ServiceExecutionPools
from mediaflow.service.request_dispatcher import ServiceRequestDispatcher
from mediaflow.service.server import PRIVATE_PORT_END, PRIVATE_PORT_START, EditorServiceServer


def _paths(root: Path) -> ServicePaths:
    return ServicePaths(
        root=root,
        lock=root / "service.lock",
        discovery=root / "discovery.json",
        log=root / "service.log",
    )


def _request(
    operation: str,
    *,
    project: str | None = None,
    arguments: dict | None = None,
    request_id: str,
    base_revision: int | None = None,
) -> dict:
    return {
        "protocol": "mediaflow-editor",
        "version": 4,
        "operation": operation,
        "project": project,
        "arguments": arguments or {},
        "request_id": request_id,
        "base_revision": base_revision,
        "actor": {"kind": "agent", "id": "service-test", "name": "Service Test"},
        "client_id": "pytest-service-client",
    }


async def test_cancelled_presentation_rpc_preserves_cancellation_without_an_unexpected_error_log(
    tmp_path: Path, monkeypatch, caplog,
) -> None:
    server = EditorServiceServer(paths=_paths(tmp_path / "service"))
    discovery = await server.start()
    monkeypatch.setenv("MEDIAFLOW_SERVICE_STATE_DIR", str(tmp_path / "service"))
    original_dispatch = server._dispatch

    def superseded():
        raise OperationCancelled("Presentation request was superseded")

    async def cancelled(method, params):
        if method == "desktop.application.call":
            return await server._execution.run("preview", superseded)
        return await original_dispatch(method, params)

    monkeypatch.setattr(server, "_dispatch", cancelled)
    try:
        with pytest.raises(CancelledError, match="superseded"):
            await EditorServiceClient(discovery).call("desktop.application.call")
        with pytest.raises(CancelledError, match="superseded"):
            await asyncio.to_thread(call_sync, "desktop.application.call")
        assert not any("RPC" in record.message and "failed" in record.message for record in caplog.records)
    finally:
        await server.stop()


def test_editor_service_deadlines_cover_loaded_windows_runtime_and_stay_bounded() -> None:
    assert service_client_module.DEFAULT_SERVICE_STARTUP_TIMEOUT_SECONDS == 60.0
    assert service_client_module.DEFAULT_RPC_TIMEOUT_SECONDS == 120.0
    with pytest.raises(ValueError, match="Service startup timeout"):
        service_client_module._validated_service_startup_timeout(math.inf)
    with pytest.raises(ValueError, match="RPC timeout"):
        service_client_module._validated_rpc_timeout(math.inf)


def test_desktop_startup_bootstraps_runtime_settings_and_workspace_in_one_rpc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict]] = []
    runtime_descriptor = RuntimeContext.discover().desktop_descriptor()
    service_settings = ServiceSettings()
    runtime_tool_status = {"operation": None, "revision": 7}
    default_media_directory = "D:/MediaFlow/Media"

    def bootstrap_call(method: str, params: dict, **_kwargs):
        calls.append((method, params))
        return {
            "runtime_descriptor": runtime_descriptor.model_dump(mode="json"),
            "settings": encode_transport(service_settings),
            "runtime_tool_status": encode_transport(runtime_tool_status),
            "default_media_directory": default_media_directory,
            "workspace": {"workspace_session_id": "workspace-one-rpc"},
        }

    monkeypatch.setattr(desktop_application_module, "call_sync", bootstrap_call)
    monkeypatch.setattr(
        desktop_application_module.DesktopSettingsRepository,
        "load",
        lambda _repository: DesktopSettings(),
    )

    application = DesktopEditorApplication()

    assert len(calls) == 1
    assert calls[0][0] == "desktop.bootstrap"
    assert calls[0][1]["client_id"].startswith("desktop-")
    assert application.workspace_session_id == "workspace-one-rpc"
    assert application.service_settings == service_settings
    assert application.initial_runtime_tool_status == runtime_tool_status
    assert application.default_media_directory == default_media_directory
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_direct_task_rpc_uses_the_canonical_automation_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEDIAFLOW_PROJECT_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("MEDIAFLOW_MEDIA_ROOT", str(tmp_path / "media"))
    server = EditorServiceServer(paths=_paths(tmp_path / "service-state"))
    discovery = await server.start()
    client = EditorServiceClient(discovery)
    try:
        created = await client.execute(
            _request(
                "project.create",
                request_id="create-direct-task-rpc-project",
                arguments={
                    "name": "Direct Task RPC",
                    "directory_name": "direct-task-rpc",
                    "profile": ProjectProfile().model_dump(
                        mode="json",
                        exclude_computed_fields=True,
                    ),
                },
            )
        )

        response = await client.call(
            "task.list",
            {
                "project": created["result"]["path"],
                "client_id": "direct-task-rpc-test",
            },
        )

        assert response["result"] == {"tasks": []}
        assert response["project_revision"] == 0
    finally:
        await server.stop()


def test_sync_shutdown_waits_until_the_resident_service_process_exits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service_root = tmp_path / "resident-service"
    monkeypatch.setenv("MEDIAFLOW_SERVICE_STATE_DIR", str(service_root))

    status = call_sync("service.status")
    discovery = ServiceDiscovery.read(service_root / "discovery.json")
    assert status["pid"] == discovery.pid
    assert discovery.belongs_to_live_process() is True

    shutdown_sync_service()

    assert discovery.belongs_to_live_process() is False
    assert not (service_root / "discovery.json").exists()


@pytest.mark.parametrize("existing_service,fail_on_exit", [(False, False), (True, False), (True, True)])
def test_desktop_exit_stops_service_and_releases_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    existing_service: bool,
    fail_on_exit: bool,
) -> None:
    from mediaflow.desktop import app as desktop_app
    from mediaflow.desktop import bootstrap

    paths = ServicePaths.discover()
    discovery: ServiceDiscovery | None = None
    project_root = tmp_path / "desktop-exit"
    if existing_service:
        call_sync("service.status")

    def run_desktop() -> int:
        nonlocal discovery
        application = DesktopEditorApplication()
        project = application.create_project(project_root, "Desktop Exit")
        project.timeline(project.get_project().main_sequence_id).add_track(TrackKind.VIDEO, "Saved track")
        discovery = ServiceDiscovery.read(paths.discovery)
        assert discovery.belongs_to_live_process()
        try:
            if fail_on_exit:
                raise RuntimeError("controlled desktop exit failure")
            return 7
        finally:
            project.close()
            application.close_client_transport()

    monkeypatch.setattr(desktop_app, "main", run_desktop)
    if fail_on_exit:
        with pytest.raises(RuntimeError, match="controlled desktop exit failure"):
            bootstrap.main()
    else:
        assert bootstrap.main() == 7

    assert discovery is not None
    assert discovery.belongs_to_live_process() is False
    assert not paths.discovery.exists()
    with ProjectRepository.open(project_root, writable=True) as repository:
        state = repository.timeline.load_timeline(repository.projects.get_project().main_sequence_id)
        assert [track.name for track in state.tracks] == ["Saved track"]


async def test_desktop_exit_keeps_external_atomic_call_until_it_finishes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = EditorServiceServer(
        paths=_paths(tmp_path / "shared-service"), application_factory=EditorApplication,
    )
    discovery = await server.start()
    client = EditorServiceClient(discovery)
    started, release = threading.Event(), threading.Event()
    original = server._operations.automation.execute

    def execute(envelope):
        if envelope.operation == "runtime.inspect":
            started.set()
            if not release.wait(10):
                raise TimeoutError("External call was not released")
            return {"ok": True, "result": {"completed": True}}
        return original(envelope)

    monkeypatch.setattr(server._operations.automation, "execute", execute)
    pending = asyncio.create_task(client.execute(_request("runtime.inspect", request_id="external-atomic")))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        assert (await client.call("service.status"))["active_task_count"] == 0
        result = await client.call("service.shutdown_when_idle")
        assert result == {"stopping": False, "deferred": True}
        assert not server._stop.is_set()
        assert not pending.done()
        release.set()
        assert await asyncio.wait_for(pending, 5) == {"ok": True, "result": {"completed": True}}
        await asyncio.wait_for(server.serve(), 3)
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await server.stop()


async def test_desktop_exit_keeps_another_workspace_connected(tmp_path: Path) -> None:
    server = EditorServiceServer(
        paths=_paths(tmp_path / "shared-workspace"), application_factory=EditorApplication,
    )
    discovery = await server.start()
    client = EditorServiceClient(discovery)
    try:
        workspace = await client.call("workspace.attach", {"client_id": "another-desktop"})
        assert (await client.call("service.shutdown_when_idle"))["deferred"] is True
        assert not server._stop.is_set()
        await client.call("workspace.detach", {
            "client_id": "another-desktop", "workspace_session_id": workspace["workspace_session_id"],
        })
        await asyncio.wait_for(server.serve(), 3)
    finally:
        await server.stop()


async def test_idle_shutdown_waits_for_cancelled_call_worker_to_finish(tmp_path: Path) -> None:
    server = EditorServiceServer(
        paths=_paths(tmp_path / "cancelled-call"), application_factory=EditorApplication,
    )
    discovery = await server.start()
    client = EditorServiceClient(discovery)
    started, release = threading.Event(), threading.Event()

    def work() -> None:
        started.set()
        release.wait(10)

    pending = asyncio.create_task(server._execution.run("runtime", work))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert server._execution.pending_count == 1
        assert (await client.call("service.shutdown_when_idle"))["deferred"] is True
        assert not server._stop.is_set()
        release.set()
        await asyncio.wait_for(server.serve(), 3)
    finally:
        release.set()
        await server.stop()


def test_service_discovery_does_not_treat_a_zombie_as_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(service_discovery_module.sys, "platform", "linux")
    started_at = time.time() - 1
    discovery = ServiceDiscovery(
        pid=1234,
        process_started_at=started_at,
        started_at=started_at,
        port=49_152,
        token="x" * 32,
    )

    class ZombieProcess:
        def is_running(self) -> bool:
            return True

        def status(self) -> str:
            return "zombie"

        def create_time(self) -> float:
            return started_at

    monkeypatch.setattr(
        service_discovery_module.psutil,
        "Process",
        lambda _pid: ZombieProcess(),
    )

    assert discovery.belongs_to_live_process() is False


def test_windows_service_discovery_checks_process_identity_without_scanning_thread_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started_at = time.time() - 1
    discovery = ServiceDiscovery(
        pid=1234,
        process_started_at=started_at,
        started_at=started_at,
        port=49_152,
        token="x" * 32,
    )

    class LiveProcess:
        def is_running(self) -> bool:
            return True

        def status(self) -> str:
            pytest.fail("Windows discovery should not scan thread suspension")

        def create_time(self) -> float:
            return started_at

    monkeypatch.setattr(service_discovery_module.sys, "platform", "win32")
    monkeypatch.setattr(service_discovery_module.psutil, "Process", lambda _pid: LiveProcess())
    assert discovery.belongs_to_live_process() is True
    discovery.process_started_at -= 1
    assert discovery.belongs_to_live_process() is False


def test_started_service_process_is_reaped_after_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class CompletedProcess:
        def poll(self) -> int:
            return 0

    process = CompletedProcess()
    monkeypatch.setitem(service_client_module._started_processes, 1234, process)

    assert service_client_module._started_process_exit(1234) == 0
    assert 1234 not in service_client_module._started_processes


def test_force_shutdown_kills_only_the_exact_stalled_service_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    discovery = ServiceDiscovery(
        pid=1234,
        process_started_at=42.0,
        started_at=43.0,
        port=64000,
        token="x" * 32,
    )

    class StalledProcess:
        pid = 1234

        def __init__(self) -> None:
            self.terminated = False
            self.killed = False

        def is_running(self) -> bool:
            return True

        def status(self) -> str:
            return psutil.STATUS_RUNNING

        def create_time(self) -> float:
            return 42.0

        def terminate(self) -> None:
            self.terminated = True

        def kill(self) -> None:
            self.killed = True

        def wait(self, timeout: float) -> int:
            assert timeout == service_client_module.SERVICE_PROCESS_TERMINATE_TIMEOUT_SECONDS
            if not self.killed:
                raise psutil.TimeoutExpired(timeout, pid=self.pid)
            return 1

    process = StalledProcess()
    monkeypatch.setattr(service_client_module.psutil, "Process", lambda _pid: process)

    service_client_module._terminate_stalled_service(discovery)

    assert process.terminated is True
    assert process.killed is True


def test_force_shutdown_never_targets_a_reused_process_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    discovery = ServiceDiscovery(
        pid=1234,
        process_started_at=42.0,
        started_at=43.0,
        port=64000,
        token="x" * 32,
    )

    class ReusedProcess:
        pid = 1234
        terminated = False

        def is_running(self) -> bool:
            return True

        def status(self) -> str:
            return psutil.STATUS_RUNNING

        def create_time(self) -> float:
            return 84.0

        def terminate(self) -> None:
            self.terminated = True

    process = ReusedProcess()
    monkeypatch.setattr(service_client_module.psutil, "Process", lambda _pid: process)

    service_client_module._terminate_stalled_service(discovery)

    assert process.terminated is False


@pytest.mark.asyncio
async def test_websocket_subscription_never_crosses_project_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEDIAFLOW_PROJECT_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("MEDIAFLOW_MEDIA_ROOT", str(tmp_path / "media"))
    server = EditorServiceServer(paths=_paths(tmp_path / "service-state"))
    discovery = await server.start()
    client = EditorServiceClient(discovery)
    profile = ProjectProfile().model_dump(
        mode="json",
        exclude_computed_fields=True,
    )
    try:
        first = await client.execute(
            _request(
                "project.create",
                request_id="create-filter-first",
                arguments={
                    "name": "Filter First",
                    "directory_name": "filter-first",
                    "profile": profile,
                },
            )
        )
        second = await client.execute(
            _request(
                "project.create",
                request_id="create-filter-second",
                arguments={
                    "name": "Filter Second",
                    "directory_name": "filter-second",
                    "profile": profile,
                },
            )
        )
        first_path = Path(first["result"]["path"])
        second_path = Path(second["result"]["path"])
        headers = {"Authorization": f"Bearer {discovery.token}"}
        async with ClientSession(headers=headers) as session:
            async with session.ws_connect(discovery.websocket_url) as websocket:
                assert (await websocket.receive_json())["type"] == "service.ready"
                await websocket.send_json(
                    {
                        "type": "project.subscribe",
                        "project": str(first_path),
                        "project_cursor": 1,
                        "task_cursor": 0,
                    }
                )
                subscribed = await websocket.receive_json()
                assert subscribed["payload"]["project_id"] == first["result"]["project"]["id"]

                await client.execute(
                    _request(
                        "timeline.track.add",
                        project=str(second_path),
                        request_id="change-filter-second",
                        base_revision=0,
                        arguments={"kind": "video", "name": "Must stay private"},
                    )
                )
                await client.execute(
                    _request(
                        "timeline.track.add",
                        project=str(first_path),
                        request_id="change-filter-first",
                        base_revision=0,
                        arguments={"kind": "video", "name": "Expected event"},
                    )
                )
                event = await websocket.receive_json(timeout=5)
                assert event["type"] == "project.changed"
                assert event["payload"]["project_id"] == first["result"]["project"]["id"]
                assert event["payload"]["request_id"] == "change-filter-first"
                with pytest.raises(TimeoutError):
                    await websocket.receive_json(timeout=0.1)
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_websocket_publishes_real_project_conflict_to_matching_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEDIAFLOW_PROJECT_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("MEDIAFLOW_MEDIA_ROOT", str(tmp_path / "media"))
    server = EditorServiceServer(paths=_paths(tmp_path / "service-state"))
    discovery = await server.start()
    client = EditorServiceClient(discovery)
    try:
        created = await client.execute(
            _request(
                "project.create",
                request_id="create-conflict-event-project",
                arguments={
                    "name": "Conflict Event Project",
                    "directory_name": "conflict-event-project",
                    "profile": ProjectProfile().model_dump(
                        mode="json",
                        exclude_computed_fields=True,
                    ),
                },
            )
        )
        project = Path(created["result"]["path"])
        project_id = created["result"]["project"]["id"]
        headers = {"Authorization": f"Bearer {discovery.token}"}
        async with ClientSession(headers=headers) as session:
            async with session.ws_connect(discovery.websocket_url) as websocket:
                assert (await websocket.receive_json())["type"] == "service.ready"
                await websocket.send_json(
                    {
                        "type": "project.subscribe",
                        "project": str(project),
                        "project_cursor": 1,
                        "task_cursor": 0,
                    }
                )
                assert (await websocket.receive_json())["type"] == "project.subscribed"
                audio = await client.execute(
                    _request(
                        "audio.inspect",
                        project=str(project),
                        request_id="conflict-event-audio",
                    )
                )
                dialogue_bus = next(item for item in audio["result"]["buses"] if item["name"] == "对白")
                await client.execute(
                    _request(
                        "audio.bus.update",
                        project=str(project),
                        request_id="conflict-event-first-write",
                        base_revision=0,
                        arguments={
                            "bus_id": dialogue_bus["id"],
                            "changes": {"gain_db": -1.0},
                        },
                    )
                )
                assert (await websocket.receive_json(timeout=5))["type"] == "project.changed"

                with pytest.raises(EditorServiceRpcError) as conflict:
                    await client.execute(
                        _request(
                            "audio.bus.update",
                            project=str(project),
                            request_id="conflict-event-stale-write",
                            base_revision=0,
                            arguments={
                                "bus_id": dialogue_bus["id"],
                                "changes": {"gain_db": -2.0},
                            },
                        )
                    )
                assert conflict.value.code == -32009
                event = await websocket.receive_json(timeout=5)
                assert event["type"] == "project.conflict"
                assert event["payload"]["project_id"] == project_id
                assert event["payload"]["project_path"] == str(project)
                assert event["payload"]["request_id"] == "conflict-event-stale-write"
                assert event["payload"]["operation"] == "audio.bus.update"
                assert event["payload"]["expected_revision"] == 0
                assert event["payload"]["current_revision"] == 1
                assert event["payload"]["conflicting_events"]
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_service_subscription_receives_real_runtime_tool_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEDIAFLOW_PROJECT_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("MEDIAFLOW_MEDIA_ROOT", str(tmp_path / "media"))
    server = EditorServiceServer(paths=_paths(tmp_path / "service-state"))
    discovery = await server.start()
    client = EditorServiceClient(discovery)
    try:
        headers = {"Authorization": f"Bearer {discovery.token}"}
        async with ClientSession(headers=headers) as session:
            async with session.ws_connect(discovery.websocket_url) as websocket:
                assert (await websocket.receive_json())["type"] == "service.ready"
                await websocket.send_json({"type": "service.subscribe"})
                subscribed = await websocket.receive_json()
                assert subscribed["type"] == "service.subscribed"

                with pytest.raises(EditorServiceRpcError):
                    await client.call(
                        "desktop.application.call",
                        {
                            "command": "recent_projects",
                            "arguments": encode_transport({"paths": 12}),
                        },
                    )
                result = await client.call(
                    "desktop.application.call",
                    {
                        "command": "run_runtime_tool",
                        "arguments": encode_transport({"operation": "inspect", "arguments": {}}),
                    },
                )
                assert isinstance(decode_transport(result), dict)
                observed: list[dict] = []
                while not observed or observed[-1]["payload"]["state"] not in {
                    "completed",
                    "failed",
                    "cancelled",
                }:
                    observed.append(await websocket.receive_json(timeout=10))
                runtime_events = [item for item in observed if item["type"] == "runtime.changed"]
                assert [item["payload"]["state"] for item in runtime_events] == [
                    "running",
                    "completed",
                ]
                assert all(item["payload"]["operation"] == "inspect" for item in runtime_events)
                assert [item["payload"]["runtime_revision"] for item in runtime_events] == [1, 2]
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_service_subscription_receives_stopping_before_socket_closes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEDIAFLOW_PROJECT_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("MEDIAFLOW_MEDIA_ROOT", str(tmp_path / "media"))
    server = EditorServiceServer(paths=_paths(tmp_path / "service-state"))
    discovery = await server.start()
    headers = {"Authorization": f"Bearer {discovery.token}"}
    stopped = False
    try:
        async with ClientSession(headers=headers) as session:
            async with session.ws_connect(discovery.websocket_url) as websocket:
                assert (await websocket.receive_json())["type"] == "service.ready"
                await websocket.send_json({"type": "service.subscribe"})
                assert (await websocket.receive_json())["type"] == "service.subscribed"
                stopping = asyncio.create_task(server.stop())
                stopping_started = time.perf_counter()
                event = await websocket.receive_json(timeout=5)
                assert event["type"] == "service.stopping"
                await websocket.close()
                await stopping
                assert time.perf_counter() - stopping_started < 2
                stopped = True
    finally:
        if not stopped:
            await server.stop()


@pytest.mark.asyncio
async def test_service_shutdown_bounds_uncooperative_websocket(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEDIAFLOW_PROJECT_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("MEDIAFLOW_MEDIA_ROOT", str(tmp_path / "media"))
    server = EditorServiceServer(paths=_paths(tmp_path / "service-state"))
    discovery = await server.start()
    headers = {"Authorization": f"Bearer {discovery.token}"}
    stopped = False
    try:
        async with ClientSession(headers=headers) as session:
            async with session.ws_connect(discovery.websocket_url) as websocket:
                assert (await websocket.receive_json())["type"] == "service.ready"
                stopping_started = time.perf_counter()
                await server.stop()
                assert time.perf_counter() - stopping_started < 3.5
                stopped = True
    finally:
        if not stopped:
            await server.stop()


@pytest.mark.asyncio
async def test_websocket_stream_delivers_real_task_and_committed_project_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEDIAFLOW_PROJECT_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("MEDIAFLOW_MEDIA_ROOT", str(tmp_path / "media"))
    server = EditorServiceServer(paths=_paths(tmp_path / "service-state"))
    discovery = await server.start()
    client = EditorServiceClient(discovery)
    source = tmp_path / "websocket-import.wav"
    _write_wave(source)
    try:
        created = await client.execute(
            _request(
                "project.create",
                request_id="create-websocket-task-project",
                arguments={
                    "name": "WebSocket Task Project",
                    "directory_name": "websocket-task-project",
                    "profile": ProjectProfile().model_dump(
                        mode="json",
                        exclude_computed_fields=True,
                    ),
                },
            )
        )
        project = Path(created["result"]["path"])
        desktop_client_id = "websocket-task-desktop"
        workspace = await client.call(
            "workspace.attach",
            {"client_id": desktop_client_id},
        )
        headers = {"Authorization": f"Bearer {discovery.token}"}
        async with ClientSession(headers=headers) as session:
            async with session.ws_connect(discovery.websocket_url) as websocket:
                assert (await websocket.receive_json())["type"] == "service.ready"
                await websocket.send_json(
                    {
                        "type": "project.subscribe",
                        "project": str(project),
                        "project_cursor": created["event"]["cursor"],
                        "task_cursor": 0,
                        "workspace_session_id": workspace["workspace_session_id"],
                        "client_id": desktop_client_id,
                    }
                )
                subscribed = await websocket.receive_json(timeout=5)
                assert subscribed["type"] == "project.subscribed"

                receipt = await client.execute(
                    _request(
                        "asset.import",
                        project=str(project),
                        request_id="websocket-real-import",
                        base_revision=0,
                        arguments={"source": str(source)},
                    )
                )
                task_id = receipt["result"]["task"]["id"]
                awaited = await client.execute(
                    _request(
                        "task.wait",
                        project=str(project),
                        request_id="wait-websocket-real-import",
                        arguments={"task_id": task_id, "timeout": 30},
                    )
                )
                assert awaited["result"]["task"]["status"] == "completed"

                observed: list[dict] = []
                deadline = asyncio.get_running_loop().time() + 5
                while not any(
                    item["type"] == "task.changed"
                    and item["payload"]["task_id"] == task_id
                    and item["payload"]["payload"]["status"] == "completed"
                    for item in observed
                ):
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        raise AssertionError(f"WebSocket missed terminal task event: {observed}")
                    observed.append(await websocket.receive_json(timeout=remaining))

        assert any(item["type"] == "project.changed" for item in observed)
        with closing(sqlite3.connect(project / "project.mfp")) as connection:
            task_events = connection.execute(
                """SELECT base_revision, project_revision, operation
                   FROM project_event
                   WHERE request_id LIKE ?
                   ORDER BY cursor""",
                (f"task-{task_id}:%",),
            ).fetchall()
        assert task_events == [(0, 1, "task.import_asset")]
        assert awaited["project_revision"] == 1
    finally:
        await server.stop()


def _write_wave(path: Path) -> None:
    sample_rate = 48_000
    frames = bytearray()
    for index in range(sample_rate // 5):
        value = int(math.sin(2 * math.pi * 440 * index / sample_rate) * 8_000)
        frames.extend(struct.pack("<h", value))
    with wave.open(str(path), "wb") as destination:
        destination.setnchannels(1)
        destination.setsampwidth(2)
        destination.setframerate(sample_rate)
        destination.writeframes(frames)


def test_service_transport_preserves_string_backed_enum_types() -> None:
    encoded = encode_transport(TransitionKind.FADE)

    assert encoded["$mediaflow_type"] == "enum"
    assert decode_transport(encoded) is TransitionKind.FADE


def test_service_transport_batches_homogeneous_domain_models() -> None:
    segments = [
        SubtitleSegment(
            document_id="document",
            start_frame=index,
            end_frame=index + 1,
            text=f"Segment {index}",
        )
        for index in range(3)
    ]

    encoded = encode_transport(segments)

    assert encoded["$mediaflow_type"] == "model_list"
    assert decode_transport(encoded) == segments


def test_service_transport_rejects_unregistered_schema_ids() -> None:
    with pytest.raises(ValueError, match="Unknown Editor Service transport schema"):
        decode_transport(
            {
                "$mediaflow_type": "model",
                "schema": "python.import.is.not.a.contract",
                "value": {},
            }
        )


def test_project_event_cursor_reports_latest_durable_event(tmp_path: Path) -> None:
    application = EditorApplication()
    project = application.create_project(tmp_path, "Cursor")
    try:
        assert project.project_event_cursor() == 0
        project.timeline(project.get_project().main_sequence_id).add_track(
            TrackKind.VIDEO,
            name="Video",
        )
        assert project.project_event_cursor() == 1
    finally:
        project.close()


def test_remote_project_close_failure_remains_retryable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class EventStream:
        project_revision = 0

        def __init__(self, *_args, **_kwargs) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    def close_call(method: str, _params: dict, **_kwargs):
        calls.append(method)
        if len(calls) == 1:
            raise TimeoutError("controlled close timeout")
        return {"released": True, "retained_for_tasks": False}

    monkeypatch.setattr(desktop_proxy_module, "_ProjectEventStream", EventStream)
    monkeypatch.setattr(desktop_proxy_module, "call_sync", close_call)
    project = desktop_proxy_module.RemoteEditorProject(
        {
            "project": str(tmp_path / "retryable-close"),
            "project_id": "retryable-close",
            "project_revision": 0,
            "project_event_cursor": 0,
            "read_only": False,
            "owns_project_writer": True,
        },
        actor=ActorIdentity(kind="human", id="desktop-retry"),
        workspace_session_id="workspace-retry",
    )

    with pytest.raises(TimeoutError, match="controlled close timeout"):
        project.close(timeout=0.1)

    assert project._closed is False
    assert project._events.closed is False
    project.close(timeout=0.1)
    assert calls == ["project.close", "project.close"]
    assert project._closed is True
    assert project._events.closed is True


@pytest.mark.asyncio
async def test_desktop_release_cannot_close_session_between_lookup_and_project_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = EditorServiceServer(paths=_paths(tmp_path / "service-state"))
    await server.start()
    try:
        operations = server._operations
        assert operations is not None
        registry = operations.registry
        project_root = tmp_path / "lifetime-boundary"
        await asyncio.to_thread(
            registry.create_desktop_project,
            project_root,
            "Lifetime Boundary",
            ProjectProfile(),
            True,
            "desktop-lifetime-test",
        )
        lookup_finished = threading.Event()
        allow_lookup_to_return = threading.Event()
        original_open_session = registry.open_session

        def paused_open_session(*args, **kwargs):
            session = original_open_session(*args, **kwargs)
            lookup_finished.set()
            if not allow_lookup_to_return.wait(5):
                raise TimeoutError("Test did not release the session lookup")
            return session

        monkeypatch.setattr(registry, "open_session", paused_open_session)
        read = asyncio.create_task(
            asyncio.to_thread(
                operations.desktop.execute_desktop_command,
                path=project_root,
                target="project",
                sequence_id="",
                command="get_project",
                arguments_value={},
                base_revision=0,
                request_id="desktop-lifetime-read",
                actor_value={"kind": "human", "id": "desktop-lifetime-test"},
            )
        )
        assert await asyncio.to_thread(lookup_finished.wait, 3)
        release = asyncio.create_task(
            asyncio.to_thread(
                registry.release_desktop_project,
                project_root,
                "desktop-lifetime-test",
                5.0,
            )
        )
        await asyncio.sleep(0.1)
        assert not release.done()

        allow_lookup_to_return.set()
        response = await asyncio.wait_for(read, timeout=5)
        await asyncio.wait_for(release, timeout=5)

        assert decode_transport(response["value"]).name == "Lifetime Boundary"
        assert not registry.has_session(project_root)
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_desktop_release_timeout_preserves_the_lease_for_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = EditorServiceServer(paths=_paths(tmp_path / "service-state"))
    await server.start()
    try:
        operations = server._operations
        assert operations is not None
        registry = operations.registry
        project_root = tmp_path / "retryable-server-close"
        registry.create_desktop_project(
            project_root,
            "Retryable server close",
            ProjectProfile(),
            True,
            "desktop-close-retry",
        )
        session = registry._sessions[project_root.resolve()]
        original_close = session.project.close
        attempts = 0

        def flaky_close(*, timeout=None) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise TimeoutError("controlled project shutdown timeout")
            original_close(timeout=timeout)

        monkeypatch.setattr(session.project, "close", flaky_close)
        with pytest.raises(TimeoutError, match="controlled project shutdown timeout"):
            registry.release_desktop_project(
                project_root,
                "desktop-close-retry",
                0.1,
            )

        assert registry.has_session(project_root)
        assert "desktop-close-retry" in registry._desktop_clients[project_root.resolve()]
        released = registry.release_desktop_project(
            project_root,
            "desktop-close-retry",
            1.0,
        )
        assert released == {"released": True, "retained_for_tasks": False}
        assert attempts == 2
        assert not registry.has_session(project_root)
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_desktop_release_has_a_real_deadline_while_calls_are_in_flight(
    tmp_path: Path,
) -> None:
    server = EditorServiceServer(paths=_paths(tmp_path / "service-state"))
    await server.start()
    allow_call_to_finish = threading.Event()
    call_entered = threading.Event()
    try:
        operations = server._operations
        assert operations is not None
        registry = operations.registry
        project_root = tmp_path / "release-deadline"
        registry.create_desktop_project(
            project_root,
            "Release deadline",
            ProjectProfile(),
            True,
            "desktop-release-deadline",
        )

        def hold_lease() -> None:
            with registry.leased_session(project_root):
                call_entered.set()
                assert allow_call_to_finish.wait(5)

        with ThreadPoolExecutor(max_workers=2) as executor:
            held = executor.submit(hold_lease)
            assert call_entered.wait(3)
            release = executor.submit(
                registry.release_desktop_project,
                project_root,
                "desktop-release-deadline",
                0.05,
            )
            time.sleep(0.15)
            completed_within_deadline = release.done()
            allow_call_to_finish.set()
            held.result(timeout=3)
            if not completed_within_deadline:
                release.result(timeout=3)

        assert completed_within_deadline is True
        with pytest.raises(TimeoutError, match="active project calls"):
            release.result(timeout=0)
        assert registry.has_session(project_root)
        assert registry.release_desktop_project(
            project_root,
            "desktop-release-deadline",
            1.0,
        ) == {"released": True, "retained_for_tasks": False}
    finally:
        allow_call_to_finish.set()
        await server.stop()


@pytest.mark.asyncio
async def test_long_task_waits_cannot_starve_service_control_work() -> None:
    execution = ServiceExecutionPools()
    release = threading.Event()
    all_waiters_started = threading.Event()
    started = 0
    started_lock = threading.Lock()

    def wait_forever() -> None:
        nonlocal started
        with started_lock:
            started += 1
            if started == 8:
                all_waiters_started.set()
        if not release.wait(5):
            raise TimeoutError("Test did not release the wait workload")

    waits = [asyncio.create_task(execution.run("wait", wait_forever)) for _ in range(8)]
    try:
        assert await asyncio.to_thread(all_waiters_started.wait, 2)
        control_thread = await asyncio.wait_for(
            execution.run("control", lambda: threading.current_thread().name),
            timeout=1,
        )
        assert control_thread.startswith("mediaflow-service-control")
    finally:
        release.set()
        await asyncio.gather(*waits)
        execution.close()


@pytest.mark.asyncio
async def test_runtime_work_cannot_starve_runtime_cancellation_control() -> None:
    execution = ServiceExecutionPools()
    release = threading.Event()
    all_workers_started = threading.Event()
    started = 0
    started_lock = threading.Lock()

    class RuntimeOperations:
        def execute_application_command(
            self,
            command: str,
            _arguments: object,
        ) -> dict[str, object]:
            nonlocal started
            if command == "run_runtime_tool":
                with started_lock:
                    started += 1
                    if started == 2:
                        all_workers_started.set()
                if not release.wait(5):
                    raise TimeoutError("Test did not release the runtime workload")
            return {"command": command}

    class Operations:
        runtime = RuntimeOperations()

    dispatcher = ServiceRequestDispatcher(
        Operations(),  # type: ignore[arg-type]
        None,
        None,
        lambda: None,
        execution,
    )
    runtime_params = {
        "command": "run_runtime_tool",
        "arguments": encode_transport({"operation": "inspect", "arguments": {}}),
    }
    active = [
        asyncio.create_task(dispatcher.dispatch("desktop.application.call", runtime_params)) for _ in range(2)
    ]
    try:
        assert await asyncio.to_thread(all_workers_started.wait, 2)
        cancelled = await asyncio.wait_for(
            dispatcher.dispatch(
                "desktop.application.call",
                {
                    "command": "cancel_runtime_tool",
                    "arguments": encode_transport({}),
                },
            ),
            timeout=1,
        )
        assert cancelled == {"command": "cancel_runtime_tool"}
    finally:
        release.set()
        await asyncio.gather(*active)
        execution.close()


@pytest.mark.asyncio
async def test_preview_and_long_running_tools_cannot_starve_home_runtime_queries() -> None:
    execution = ServiceExecutionPools()
    release = threading.Event()
    preview_started = threading.Event()
    tool_started = threading.Event()
    counters = {"preview": 0, "tool": 0}
    counters_lock = threading.Lock()

    def hold(workload: str, expected: int, ready: threading.Event) -> None:
        with counters_lock:
            counters[workload] += 1
            if counters[workload] == expected:
                ready.set()
        if not release.wait(5):
            raise TimeoutError(f"Test did not release the {workload} workload")

    preview = [
        asyncio.create_task(execution.run("preview", hold, "preview", 4, preview_started))
        for _ in range(4)
    ]
    tools = [
        asyncio.create_task(execution.run("tool", hold, "tool", 2, tool_started))
        for _ in range(2)
    ]
    try:
        assert await asyncio.to_thread(preview_started.wait, 2)
        assert await asyncio.to_thread(tool_started.wait, 2)
        results = await asyncio.wait_for(
            asyncio.gather(
                execution.run("runtime", lambda: "recent-projects"),
                execution.run("runtime", lambda: "runtime-status"),
                execution.run("runtime", lambda: "encoder-options"),
            ),
            timeout=1,
        )
        assert results == ["recent-projects", "runtime-status", "encoder-options"]
    finally:
        release.set()
        await asyncio.gather(*preview, *tools)
        execution.close()


@pytest.mark.asyncio
async def test_runtime_work_cannot_starve_desktop_bootstrap_snapshot() -> None:
    execution = ServiceExecutionPools()
    release = threading.Event()
    all_runtime_workers_started = threading.Event()
    started = 0
    started_lock = threading.Lock()

    class RuntimeOperations:
        def execute_application_command(
            self,
            command: str,
            _arguments: object,
        ) -> dict[str, object]:
            nonlocal started
            if command == "runtime_tool_status":
                with started_lock:
                    started += 1
                    if started == 4:
                        all_runtime_workers_started.set()
                if not release.wait(5):
                    raise TimeoutError("Test did not release the runtime workload")
            return {"command": command}

        @staticmethod
        def desktop_bootstrap() -> dict[str, object]:
            return {"default_media_directory": "D:/MediaFlow/Media"}

    class Operations:
        runtime = RuntimeOperations()

    class Workspaces:
        @staticmethod
        def attach(*, client_id: str) -> dict[str, str]:
            return {
                "workspace_session_id": "bootstrap-under-runtime-load",
                "client_id": client_id,
            }

    dispatcher = ServiceRequestDispatcher(
        Operations(),  # type: ignore[arg-type]
        Workspaces(),  # type: ignore[arg-type]
        None,
        lambda: None,
        execution,
    )
    runtime_params = {
        "command": "runtime_tool_status",
        "arguments": encode_transport({}),
    }
    active = [
        asyncio.create_task(dispatcher.dispatch("desktop.application.call", runtime_params))
        for _ in range(4)
    ]
    try:
        assert await asyncio.to_thread(all_runtime_workers_started.wait, 2)
        bootstrap = await asyncio.wait_for(
            dispatcher.dispatch(
                "desktop.bootstrap",
                {"client_id": "desktop-under-runtime-load"},
            ),
            timeout=1,
        )
        assert bootstrap == {
            "default_media_directory": "D:/MediaFlow/Media",
            "workspace": {
                "workspace_session_id": "bootstrap-under-runtime-load",
                "client_id": "desktop-under-runtime-load",
            },
        }
    finally:
        release.set()
        await asyncio.gather(*active)
        execution.close()


@pytest.mark.asyncio
async def test_closing_one_project_does_not_block_another_project_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = EditorServiceServer(paths=_paths(tmp_path / "service-state"))
    await server.start()
    close_entered = threading.Event()
    allow_close = threading.Event()
    try:
        operations = server._operations
        assert operations is not None
        registry = operations.registry
        first_root = tmp_path / "slow-close"
        second_root = tmp_path / "unrelated-project"
        registry.create_desktop_project(
            first_root,
            "Slow close",
            ProjectProfile(),
            True,
            "desktop-slow-close",
        )
        registry.create_desktop_project(
            second_root,
            "Unrelated project",
            ProjectProfile(),
            True,
            "desktop-unrelated",
        )
        first_session = registry._sessions[first_root.resolve()]
        original_close = first_session.project.close

        def slow_close(*, timeout=None) -> None:
            close_entered.set()
            if not allow_close.wait(5):
                raise TimeoutError("Test did not release the slow close")
            original_close(timeout=timeout)

        monkeypatch.setattr(first_session.project, "close", slow_close)
        closing = asyncio.create_task(
            asyncio.to_thread(
                registry.release_desktop_project,
                first_root,
                "desktop-slow-close",
                5.0,
            )
        )
        assert await asyncio.to_thread(close_entered.wait, 2)

        with registry.leased_session(second_root) as unrelated:
            assert unrelated.project.get_project().name == "Unrelated project"
        assert not closing.done()

        allow_close.set()
        assert await closing == {"released": True, "retained_for_tasks": False}
    finally:
        allow_close.set()
        await server.stop()


@pytest.mark.asyncio
async def test_service_owns_user_lock_before_application_construction(tmp_path: Path) -> None:
    paths = _paths(tmp_path / "service-state")
    calls: list[str] = []

    class FakeApplication:
        pass

    def factory():
        probe = ProcessFileLock(paths.lock)
        assert probe.acquire() is False
        calls.append("constructed-after-lock")
        return FakeApplication()

    first = EditorServiceServer(paths=paths, application_factory=factory)
    discovery = await first.start()
    try:
        assert PRIVATE_PORT_START <= discovery.port <= PRIVATE_PORT_END
        assert discovery.schema_version == 2
        assert discovery.started_at >= discovery.process_started_at
        assert calls == ["constructed-after-lock"]
        assert ServiceDiscovery.read(paths.discovery) == discovery
        second_calls: list[str] = []
        second = EditorServiceServer(
            paths=paths,
            application_factory=lambda: second_calls.append("constructed"),
        )
        with pytest.raises(RuntimeError, match="already owns"):
            await second.start()
        assert second_calls == []
    finally:
        await first.stop()


@pytest.mark.asyncio
async def test_real_service_commits_event_then_pushes_and_replays_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_root = tmp_path / "projects"
    media_root = tmp_path / "media"
    monkeypatch.setenv("MEDIAFLOW_PROJECT_ROOT", str(project_root))
    monkeypatch.setenv("MEDIAFLOW_MEDIA_ROOT", str(media_root))
    server = EditorServiceServer(paths=_paths(tmp_path / "service-state"))
    discovery = await server.start()
    client = EditorServiceClient(discovery)
    try:
        created = await client.execute(
            _request(
                "project.create",
                request_id="create-service-project",
                arguments={
                    "name": "Service Project",
                    "directory_name": "service-project",
                    "profile": {
                        "width": 1920,
                        "height": 1080,
                        "fps_numerator": 30,
                        "fps_denominator": 1,
                        "color_mode": "sdr_bt709",
                        "bit_depth": 8,
                        "audio_sample_rate": 48000,
                        "audio_channels": 2,
                    },
                },
            )
        )
        project = Path(created["result"]["path"])
        assert created["project_revision"] == 0
        assert created["event"]["operation"] == "project.create"
        with pytest.raises(EditorServiceRpcError) as unnecessary_upgrade:
            await client.execute(
                _request(
                    "project.upgrade",
                    project=str(project),
                    request_id="upgrade-current-service-project",
                    base_revision=0,
                )
            )
        assert unnecessary_upgrade.value.code == -32602
        assert "current schema" in str(unnecessary_upgrade.value)
        sequence_id = created["result"]["project"]["main_sequence_id"]

        headers = {"Authorization": f"Bearer {discovery.token}"}
        async with ClientSession(headers=headers) as session:
            async with session.ws_connect(discovery.websocket_url) as websocket:
                ready = await websocket.receive_json()
                assert ready["type"] == "service.ready"
                await websocket.send_json(
                    {
                        "type": "project.subscribe",
                        "project": str(project),
                        "project_cursor": 1,
                        "task_cursor": 0,
                    }
                )
                subscribed = await websocket.receive_json()
                assert subscribed["type"] == "project.subscribed"

                changed = await client.execute(
                    _request(
                        "timeline.track.add",
                        project=str(project),
                        request_id="add-service-track",
                        base_revision=0,
                        arguments={"kind": "video", "name": "Agent video"},
                    )
                )
                pushed = await websocket.receive_json(timeout=5)

        assert changed["project_revision"] == 1
        assert changed["event"]["cursor"] == 2
        assert changed["event"]["operation"] == "timeline.track.add"
        track_id = changed["result"]["track"]["id"]
        assert changed["event"]["write_set"] == [
            f"/sequences/{sequence_id}/tracks/{track_id}",
            f"/sequences/{sequence_id}/tracks/order",
        ]
        assert changed["event"]["changes"][0]["action"] == "create"
        assert changed["event"]["changes"][0]["value"]["id"] == track_id
        assert pushed["type"] == "project.changed"
        assert pushed["payload"]["project_revision"] == 1
        assert pushed["payload"]["operation_result"] == changed["result"]

        replay = await client.call(
            "project.events",
            {"project": str(project), "after_cursor": 1},
        )
        assert [item["operation"] for item in replay] == ["timeline.track.add"]
        with closing(sqlite3.connect(project / "project.mfp")) as connection:
            stored = connection.execute(
                "SELECT project_revision, operation FROM project_event ORDER BY cursor"
            ).fetchall()
        assert stored == [(0, "project.create"), (1, "timeline.track.add")]

        audio = await client.execute(
            _request(
                "audio.inspect",
                project=str(project),
                request_id="inspect-audio",
                arguments={"sequence_id": sequence_id},
            )
        )
        dialogue_bus = next(item for item in audio["result"]["buses"] if item["name"] == "对白")
        rebased = await client.execute(
            _request(
                "audio.bus.update",
                project=str(project),
                request_id="rebase-disjoint-audio",
                base_revision=0,
                arguments={
                    "bus_id": dialogue_bus["id"],
                    "changes": {"gain_db": -2.0},
                },
            )
        )
        assert rebased["rebased_from"] == 0
        assert rebased["project_revision"] == 2
        assert rebased["result"]["bus"]["gain_db"] == -2.0

        stale_track = await client.execute(
            _request(
                "timeline.track.add",
                project=str(project),
                request_id="stale-service-track",
                base_revision=0,
                arguments={"kind": "audio", "name": "Stale audio"},
            )
        )
        assert stale_track["rebased_from"] == 0
        assert stale_track["project_revision"] == 3
        assert stale_track["result"]["track"]["name"] == "Stale audio"

        batch_requests = [
            _request(
                "timeline.track.add",
                project=str(project),
                request_id=f"batch-track-{kind}",
                base_revision=2,
                arguments={
                    "sequence_id": sequence_id,
                    "kind": kind,
                    "name": name,
                },
            )
            for kind, name in (("video", "Batch video"), ("audio", "Batch audio"))
        ]
        batch = await client.call(
            "operation.execute_batch",
            {
                "batch_id": "agent-batch-1",
                "label": "AI adds paired tracks",
                "requests": batch_requests,
            },
        )
        assert batch["project_revision"] == 4
        assert batch["event"]["operation"] == "operation.execute_batch"
        assert batch["event"]["undo_group_id"] == "agent-batch-1"
        assert [item["request_id"] for item in batch["results"]] == [
            "batch-track-video",
            "batch-track-audio",
        ]
        history = await client.call("history.list", {"project": str(project)})
        assert history["can_undo"] is True
        assert history["can_redo"] is False
        assert history["items"][-1]["id"] == "agent-batch-1"
        summary = await client.call(
            "history.list",
            {"project": str(project), "include_items": False},
        )
        assert summary == {
            "project_revision": history["project_revision"],
            "items": [],
            "can_undo": True,
            "can_redo": False,
        }

        undone = await client.call(
            "history.undo",
            {
                "project": str(project),
                "request_id": "undo-agent-batch",
                "base_revision": 4,
                "actor": batch_requests[0]["actor"],
                "undo_group_id": "agent-batch-1",
            },
        )
        assert undone["project_revision"] == 5
        timeline = await client.execute(
            _request(
                "timeline.get",
                project=str(project),
                request_id="get-timeline-after-undo",
                arguments={"sequence_id": sequence_id},
            )
        )
        track_names = {item["name"] for item in timeline["result"]["timeline"]["tracks"]}
        assert "Batch video" not in track_names
        assert "Batch audio" not in track_names

        batch_retry = await client.call(
            "operation.execute_batch",
            {
                "batch_id": "agent-batch-1",
                "label": "AI adds paired tracks",
                "requests": batch_requests,
            },
        )
        assert batch_retry["project_revision"] == 5
        assert batch_retry["event"]["cursor"] == batch["event"]["cursor"]
        assert batch_retry["event"]["operation"] == "operation.execute_batch"

        exact_retry = await client.execute(
            _request(
                "audio.bus.update",
                project=str(project),
                request_id="rebase-disjoint-audio",
                base_revision=0,
                arguments={
                    "bus_id": dialogue_bus["id"],
                    "changes": {"gain_db": -2.0},
                },
            )
        )
        assert exact_retry["project_revision"] == 5
        assert exact_retry["result"] == rebased["result"]
        with closing(sqlite3.connect(project / "project.mfp")) as connection:
            assert (
                connection.execute(
                    "SELECT COUNT(*) FROM project_event WHERE request_id=?",
                    ("rebase-disjoint-audio",),
                ).fetchone()[0]
                == 1
            )
            assert (
                connection.execute(
                    "SELECT COUNT(*) FROM project_event WHERE undo_group_id=?",
                    ("agent-batch-1",),
                ).fetchone()[0]
                == 2
            )
            assert (
                connection.execute(
                    "SELECT COUNT(*) FROM undo_group WHERE id=?",
                    ("agent-batch-1",),
                ).fetchone()[0]
                == 1
            )
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_history_survives_service_restart_and_redo_restores_the_edit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEDIAFLOW_PROJECT_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("MEDIAFLOW_MEDIA_ROOT", str(tmp_path / "media"))
    service_paths = _paths(tmp_path / "service-state")
    server = EditorServiceServer(paths=service_paths)
    discovery = await server.start()
    client = EditorServiceClient(discovery)
    created = await client.execute(
        _request(
            "project.create",
            request_id="create-restart-history-project",
            arguments={
                "name": "Restart History",
                "directory_name": "restart-history",
                "profile": ProjectProfile().model_dump(
                    mode="json",
                    exclude_computed_fields=True,
                ),
            },
        )
    )
    project = Path(created["result"]["path"])
    sequence_id = created["result"]["project"]["main_sequence_id"]
    changed = await client.execute(
        _request(
            "timeline.track.add",
            project=str(project),
            request_id="restart-history-track",
            base_revision=0,
            arguments={
                "sequence_id": sequence_id,
                "kind": "video",
                "name": "Restarted track",
            },
        )
    )
    assert changed["project_revision"] == 1
    await server.stop()

    restarted = EditorServiceServer(paths=service_paths)
    restarted_discovery = await restarted.start()
    restarted_client = EditorServiceClient(restarted_discovery)
    try:
        history = await restarted_client.call(
            "history.list",
            {"project": str(project)},
        )
        assert [item["id"] for item in history["items"]] == ["restart-history-track"]
        undone = await restarted_client.call(
            "history.undo",
            {
                "project": str(project),
                "request_id": "restart-history-undo",
                "base_revision": 1,
                "actor": _request(
                    "timeline.get",
                    request_id="actor-template",
                )["actor"],
            },
        )
        assert undone["project_revision"] == 2
        assert undone["result"]["can_redo"] is True
        after_undo = await restarted_client.execute(
            _request(
                "timeline.get",
                project=str(project),
                request_id="restart-history-after-undo",
                arguments={"sequence_id": sequence_id},
            )
        )
        assert all(track["name"] != "Restarted track" for track in after_undo["result"]["timeline"]["tracks"])

        redone = await restarted_client.call(
            "history.redo",
            {
                "project": str(project),
                "request_id": "restart-history-redo",
                "base_revision": 2,
                "actor": _request(
                    "timeline.get",
                    request_id="actor-template",
                )["actor"],
            },
        )
        assert redone["project_revision"] == 3
        after_redo = await restarted_client.execute(
            _request(
                "timeline.get",
                project=str(project),
                request_id="restart-history-after-redo",
                arguments={"sequence_id": sequence_id},
            )
        )
        assert any(track["name"] == "Restarted track" for track in after_redo["result"]["timeline"]["tracks"])
    finally:
        await restarted.stop()


@pytest.mark.asyncio
async def test_history_undo_rejects_a_later_overlapping_edit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEDIAFLOW_PROJECT_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("MEDIAFLOW_MEDIA_ROOT", str(tmp_path / "media"))
    server = EditorServiceServer(paths=_paths(tmp_path / "service-state"))
    discovery = await server.start()
    client = EditorServiceClient(discovery)
    try:
        created = await client.execute(
            _request(
                "project.create",
                request_id="create-history-conflict-project",
                arguments={
                    "name": "History Conflict",
                    "directory_name": "history-conflict",
                    "profile": ProjectProfile().model_dump(
                        mode="json",
                        exclude_computed_fields=True,
                    ),
                },
            )
        )
        project = Path(created["result"]["path"])
        sequence_id = created["result"]["project"]["main_sequence_id"]
        for revision, request_id, name in (
            (0, "history-conflict-first", "First track"),
            (1, "history-conflict-second", "Second track"),
        ):
            await client.execute(
                _request(
                    "timeline.track.add",
                    project=str(project),
                    request_id=request_id,
                    base_revision=revision,
                    arguments={
                        "sequence_id": sequence_id,
                        "kind": "video",
                        "name": name,
                    },
                )
            )
        with pytest.raises(EditorServiceRpcError) as conflict:
            await client.call(
                "history.undo",
                {
                    "project": str(project),
                    "request_id": "history-conflict-undo",
                    "base_revision": 2,
                    "actor": _request(
                        "timeline.get",
                        request_id="actor-template",
                    )["actor"],
                    "undo_group_id": "history-conflict-first",
                },
            )
        assert conflict.value.code == -32009
        assert conflict.value.data["conflicting_events"][0]["request_id"] == ("history-conflict-second")
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_task_request_releases_foreground_gate_but_keeps_real_writes_serialized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEDIAFLOW_PROJECT_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("MEDIAFLOW_MEDIA_ROOT", str(tmp_path / "media"))
    entered = threading.Event()
    release = threading.Event()
    original_import = AssetTaskHandlers.import_asset

    def paused_import(self, context):
        entered.set()
        if not release.wait(10):
            raise TimeoutError("Test did not release the real import handler")
        return original_import(self, context)

    monkeypatch.setattr(AssetTaskHandlers, "import_asset", paused_import)
    server = EditorServiceServer(paths=_paths(tmp_path / "service-state"))
    discovery = await server.start()
    client = EditorServiceClient(discovery)
    source = tmp_path / "concurrent-tone.wav"
    _write_wave(source)
    pending_import: asyncio.Task | None = None
    pending_wait: asyncio.Task | None = None
    try:
        created = await client.execute(
            _request(
                "project.create",
                request_id="create-concurrent-project",
                arguments={
                    "name": "Concurrent Project",
                    "directory_name": "concurrent-project",
                    "profile": {
                        "width": 1920,
                        "height": 1080,
                        "fps_numerator": 30,
                        "fps_denominator": 1,
                        "color_mode": "sdr_bt709",
                        "bit_depth": 8,
                        "audio_sample_rate": 48000,
                        "audio_channels": 2,
                    },
                },
            )
        )
        project = Path(created["result"]["path"])
        sequence_id = created["result"]["project"]["main_sequence_id"]
        pending_import = asyncio.create_task(
            client.execute(
                _request(
                    "asset.import",
                    project=str(project),
                    request_id="concurrent-real-import",
                    base_revision=0,
                    arguments={"source": str(source)},
                )
            )
        )
        assert await asyncio.to_thread(entered.wait, 5)
        imported = await asyncio.wait_for(pending_import, timeout=3)
        pending_import = None
        imported_task_id = imported["result"]["task"]["id"]
        pending_wait = asyncio.create_task(
            client.execute(
                _request(
                    "task.wait",
                    project=str(project),
                    request_id="wait-concurrent-real-import",
                    arguments={"task_id": imported_task_id, "timeout": 30},
                )
            )
        )
        await asyncio.sleep(0.1)
        assert not pending_wait.done()

        foreground = await asyncio.wait_for(
            client.execute(
                _request(
                    "timeline.track.add",
                    project=str(project),
                    request_id="foreground-during-import",
                    base_revision=0,
                    arguments={
                        "sequence_id": sequence_id,
                        "kind": "video",
                        "name": "Visible during import",
                    },
                )
            ),
            timeout=3,
        )
        assert foreground["project_revision"] == 1
        release.set()
        waited = await asyncio.wait_for(pending_wait, timeout=30)
        pending_wait = None
        assert waited["result"]["task"]["status"] == "completed"
        inspected = await client.execute(
            _request(
                "project.inspect",
                project=str(project),
                request_id="inspect-concurrent-project",
            )
        )
        assert len(inspected["result"]["assets"]) == 1
        timeline = await client.execute(
            _request(
                "timeline.get",
                project=str(project),
                request_id="inspect-concurrent-timeline",
                arguments={"sequence_id": sequence_id},
            )
        )
        assert "Visible during import" in {
            track["name"] for track in timeline["result"]["timeline"]["tracks"]
        }
    finally:
        release.set()
        if pending_import is not None:
            await asyncio.gather(pending_import, return_exceptions=True)
        if pending_wait is not None:
            await asyncio.gather(pending_wait, return_exceptions=True)
        await server.stop()


@pytest.mark.asyncio
async def test_async_task_receipt_recovers_after_scheduling_persistence_fault(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEDIAFLOW_PROJECT_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("MEDIAFLOW_MEDIA_ROOT", str(tmp_path / "media"))
    server = EditorServiceServer(paths=_paths(tmp_path / "service-state"))
    discovery = await server.start()
    client = EditorServiceClient(discovery)
    source = tmp_path / "recoverable-tone.wav"
    _write_wave(source)
    try:
        created = await client.execute(
            _request(
                "project.create",
                request_id="create-recovery-project",
                arguments={
                    "name": "Recovery Project",
                    "directory_name": "recovery-project",
                    "profile": {
                        "width": 1920,
                        "height": 1080,
                        "fps_numerator": 30,
                        "fps_denominator": 1,
                        "color_mode": "sdr_bt709",
                        "bit_depth": 8,
                        "audio_sample_rate": 48000,
                        "audio_channels": 2,
                    },
                },
            )
        )
        project = Path(created["result"]["path"])
        original_save = ProjectOperationRepository.save_result
        injected = False

        def fail_once(self, request_id, operation, input_hash, result):
            nonlocal injected
            if request_id == "recover-running-import" and not injected:
                injected = True
                raise RuntimeError("injected fault after real task result")
            return original_save(self, request_id, operation, input_hash, result)

        monkeypatch.setattr(ProjectOperationRepository, "save_result", fail_once)
        request = _request(
            "asset.import",
            project=str(project),
            request_id="recover-running-import",
            base_revision=0,
            arguments={"source": str(source)},
        )
        with pytest.raises(EditorServiceRpcError, match="injected fault"):
            await client.execute(request)

        deadline = time.monotonic() + 10
        while True:
            before_retry = await client.execute(
                _request(
                    "project.inspect",
                    project=str(project),
                    request_id="inspect-before-retry",
                )
            )
            if before_retry["result"]["assets"] and any(
                task["status"] == "completed" for task in before_retry["result"]["tasks"]
            ):
                break
            if time.monotonic() >= deadline:
                raise AssertionError("Service did not commit the asynchronous task result")
            await asyncio.sleep(0.05)
        imported_tasks = [
            task
            for task in before_retry["result"]["tasks"]
            if task.get("idempotency_key") == "automation:recover-running-import:asset.import"
        ]
        assert len(imported_tasks) == 1
        assert imported_tasks[0]["status"] == "completed"
        assert len(before_retry["result"]["assets"]) == 1
        with closing(sqlite3.connect(project / "project.mfp")) as connection:
            assert (
                connection.execute(
                    "SELECT state FROM automation_request WHERE request_id=?",
                    ("recover-running-import",),
                ).fetchone()[0]
                == "running"
            )
            assert connection.execute(
                "SELECT task_id FROM task_consumption WHERE task_id=?",
                (imported_tasks[0]["id"],),
            ).fetchone() == (imported_tasks[0]["id"],)

        monkeypatch.setattr(ProjectOperationRepository, "save_result", original_save)
        recovered = await client.execute(request)
        assert recovered["rebased_from"] == 0
        assert recovered["result"]["task"]["id"] == imported_tasks[0]["id"]
        assert recovered["result"]["task"]["status"] == "completed"
        with closing(sqlite3.connect(project / "project.mfp")) as connection:
            receipt = connection.execute(
                "SELECT state FROM automation_request WHERE request_id=?",
                ("recover-running-import",),
            ).fetchone()
        assert receipt == ("completed",)
    finally:
        await server.stop()


def test_desktop_and_agent_share_service_writer_and_live_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service_state = tmp_path / "service-state"
    monkeypatch.setenv("MEDIAFLOW_SERVICE_STATE_DIR", str(service_state))
    monkeypatch.setenv("MEDIAFLOW_PROJECT_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("MEDIAFLOW_MEDIA_ROOT", str(tmp_path / "media"))
    application = DesktopEditorApplication()
    project = application.create_project(tmp_path / "desktop-project", "Desktop Project")
    observed: list[ProjectChangeEvent] = []
    token = project.subscribe_project_events(observed.append, include_snapshot=False)
    try:
        document = project.get_project()
        timeline = project.timeline(document.main_sequence_id)
        human_track = timeline.add_track(TrackKind.VIDEO, "Human video")
        assert human_track.name == "Human video"
        human_revision = project.content_revision()
        time.sleep(0.1)
        assert observed == []

        changed = execute_sync(
            _request(
                "timeline.track.add",
                project=str(project.project_dir),
                request_id="agent-live-track",
                base_revision=human_revision,
                arguments={
                    "sequence_id": document.main_sequence_id,
                    "kind": "audio",
                    "name": "Agent audio",
                },
            )
        )
        deadline = time.monotonic() + 5
        while not any(event.request_id == "agent-live-track" for event in observed):
            if time.monotonic() >= deadline:
                raise AssertionError("Desktop did not receive the committed agent event")
            time.sleep(0.02)

        assert changed["project_revision"] == human_revision + 1
        assert {track.name for track in timeline.state.tracks} >= {
            "Human video",
            "Agent audio",
        }
        project.begin_draft(f"/sequences/{document.main_sequence_id}/tracks")
        second_agent = execute_sync(
            _request(
                "timeline.track.add",
                project=str(project.project_dir),
                request_id="agent-conflicting-track",
                base_revision=changed["project_revision"],
                arguments={
                    "sequence_id": document.main_sequence_id,
                    "kind": "video",
                    "name": "Agent conflict",
                },
            )
        )
        deadline = time.monotonic() + 5
        while project.known_content_revision < second_agent["project_revision"]:
            if time.monotonic() >= deadline:
                raise AssertionError("Desktop revision did not follow the agent event")
            time.sleep(0.02)
        rebased_local = timeline.add_track(TrackKind.AUDIO, "Human stale draft")
        assert rebased_local.name == "Human stale draft"
        assert {track.name for track in timeline.state.tracks} >= {
            "Agent conflict",
            "Human stale draft",
        }
        assert timeline.can_undo is True
        timeline.undo()
        assert "Human stale draft" not in {track.name for track in timeline.state.tracks}
        assert "Agent conflict" in {track.name for track in timeline.state.tracks}
        assert timeline.can_redo is True
        timeline.redo()
        assert "Human stale draft" in {track.name for track in timeline.state.tracks}
        with closing(sqlite3.connect(project.project_dir / "project.mfp")) as connection:
            actors = [
                row[0]
                for row in connection.execute(
                    "SELECT json_extract(actor_json, '$.kind') FROM project_event ORDER BY cursor"
                )
            ]
            operations = [
                row[0] for row in connection.execute("SELECT operation FROM project_event ORDER BY cursor")
            ]
        assert actors == ["human", "agent", "agent", "human", "human", "human"]
        assert operations[-2:] == ["history.undo", "history.redo"]
    finally:
        project.unsubscribe_project_events(token)
        project.close()
        call_sync("service.shutdown", start_if_needed=False)


def test_agent_event_updates_the_qml_bound_track_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    qapp,
) -> None:
    service_state = tmp_path / "service-state"
    monkeypatch.setenv("MEDIAFLOW_SERVICE_STATE_DIR", str(service_state))
    monkeypatch.setenv("MEDIAFLOW_PROJECT_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("MEDIAFLOW_MEDIA_ROOT", str(tmp_path / "media"))
    controllers = EditorControllers(application=DesktopEditorApplication())
    try:
        controllers.session.lifecycle.create_and_open(
            tmp_path,
            "QML Service Projection",
        )
        project = controllers.session.state.binding.current
        assert project is not None
        document = project.get_project()
        changed = execute_sync(
            _request(
                "timeline.track.add",
                project=str(project.project_dir),
                request_id="agent-qml-track",
                base_revision=project.content_revision(),
                arguments={
                    "sequence_id": document.main_sequence_id,
                    "kind": "video",
                    "name": "Agent visible in QML",
                },
            )
        )
        model = controllers.timeline_view.tracksModel
        roles = {bytes(name).decode("utf-8"): role for role, name in model.roleNames().items()}
        deadline = time.monotonic() + 5
        while True:
            qapp.processEvents()
            names = {model.data(model.index(row), roles["name"]) for row in range(model.rowCount())}
            if "Agent visible in QML" in names:
                break
            if time.monotonic() >= deadline:
                raise AssertionError("The QML-bound track model did not apply the agent event")
            time.sleep(0.02)
        assert project.known_content_revision == changed["project_revision"]
        assert controllers.timeline_view.tracksModel is controllers.session.models.tracks
    finally:
        controllers.shutdown()
        call_sync("service.shutdown", {"force": True}, start_if_needed=False)


def _execute_cli_request(request: dict) -> dict:
    completed = subprocess.run(
        [sys.executable, "-m", "mediaflow.cli", "execute", "--request", "-"],
        input=json.dumps(request), capture_output=True, text=True, encoding="utf-8",
        cwd=Path(__file__).resolve().parents[3], timeout=30, check=False,
    )
    assert completed.returncode == 0, (completed.stdout, completed.stderr)
    response = json.loads(completed.stdout)
    assert response["ok"] is True, response
    return response["result"]


def test_cli_changes_refresh_home_after_the_project_is_closed(tmp_path: Path, qtbot) -> None:
    controllers = EditorControllers(application=DesktopEditorApplication())
    try:
        controllers.session.lifecycle.create_and_open(tmp_path, "Home live updates")
        root = controllers.session.state.binding.require_current().project_dir
        controllers.workspace_project.closeProject()
        qtbot.waitUntil(lambda: not controllers.workspace.projectReleasePending, timeout=5000)
        model = controllers.workspace.recentProjectsModel
        qtbot.waitUntil(lambda: model.rowCount() == 1, timeout=5000)
        assert controllers.session.state.binding.current is None
        renamed = _execute_cli_request(_request(
            "project.rename", project=str(root), request_id="home-cli-rename", base_revision=0,
            arguments={"name": "Renamed by CLI"},
        ))
        qtbot.waitUntil(lambda: model.get(0)["name"] == "Renamed by CLI", timeout=5000)

        source = tmp_path / "recording.wav"
        source.write_bytes(b"intentionally invalid media")
        receipt = _execute_cli_request(_request(
            "asset.import", project=str(root), request_id="home-cli-failed-import",
            base_revision=renamed["project_revision"], arguments={"source": str(source)},
        ))
        failed = _execute_cli_request(_request(
            "task.wait", project=str(root), request_id="home-cli-wait-failure",
            arguments={"task_id": receipt["result"]["task"]["id"], "timeout": 20},
        ))
        assert failed["result"]["task"]["status"] == "failed"
        qtbot.waitUntil(lambda: controllers.workspace.homeSummary["failedTaskCount"] == 1, timeout=5000)
        assert model.get(0)["failedTaskCount"] == 1

        _write_wave(source)
        receipt = _execute_cli_request(_request(
            "asset.import", project=str(root), request_id="home-cli-successful-retry",
            base_revision=failed["project_revision"], arguments={"source": str(source)},
        ))
        succeeded = _execute_cli_request(_request(
            "task.wait", project=str(root), request_id="home-cli-wait-success",
            arguments={"task_id": receipt["result"]["task"]["id"], "timeout": 20},
        ))
        assert succeeded["result"]["task"]["status"] == "completed"
        qtbot.waitUntil(
            lambda: controllers.workspace.homeSummary["failedTaskCount"] == 0
            and controllers.workspace.homeSummary["runningTaskCount"] == 0, timeout=5000,
        )
        assert model.get(0)["failedTaskCount"] == 0
        assert controllers.session.state.binding.current is None
    finally:
        controllers.shutdown()
        shutdown_sync_service()
        controllers.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def test_cli_import_and_subtitle_edit_update_the_open_desktop(tmp_path: Path, qtbot) -> None:
    controllers = EditorControllers(application=DesktopEditorApplication())
    errors = []
    controllers.session.events.errorOccurred.connect(errors.append)
    try:
        controllers.session.lifecycle.create_and_open(tmp_path, "Open CLI updates")
        project = controllers.session.state.binding.require_current()
        root = str(project.project_dir)
        source = tmp_path / "subtitles.srt"
        source.write_text("1\n00:00:00,000 --> 00:00:01,000\nOriginal text\n", encoding="utf-8")
        receipt = _execute_cli_request(_request(
            "task.start", project=root, request_id="open-cli-import-subtitle",
            base_revision=project.content_revision(), arguments={
                "sequence_id": project.get_project().main_sequence_id,
                "task_command": ImportAssetCommand(
                    source_path=str(source), purpose="subtitle",
                ).model_dump(mode="json"),
            },
        ))
        imported = _execute_cli_request(_request(
            "task.wait", project=root, request_id="open-cli-wait-subtitle",
            arguments={"task_id": receipt["result"]["task"]["id"], "timeout": 20},
        ))
        assert imported["result"]["task"]["status"] == "completed"
        models = controllers.session.models
        qtbot.waitUntil(
            lambda: models.assets.rowCount() == 1 and models.documents.rowCount() == 1, timeout=5000,
        )
        qtbot.waitUntil(lambda: models.segments.rowCount() == 1, timeout=5000)
        document_id = models.documents.get(0)["documentId"]
        segment = project.list_subtitle_segments(document_id)[0]
        _execute_cli_request(_request(
            "subtitle.segment.update", project=root, request_id="open-cli-edit-subtitle",
            base_revision=project.content_revision(), arguments={
                "document_id": document_id, "segment_id": segment.id,
                "start_frame": segment.start_frame, "end_frame": segment.end_frame,
                "text": "Updated by the external Agent",
            },
        ))
        qtbot.waitUntil(
            lambda: models.segments.get(0)["text"] == "Updated by the external Agent", timeout=5000,
        )
        assert controllers.session.state.binding.current is project
        assert errors == []
    finally:
        controllers.shutdown()
        shutdown_sync_service()
        controllers.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def test_external_project_update_retries_after_a_transient_read_failure(
    tmp_path: Path, monkeypatch, qtbot,
) -> None:
    controllers = EditorControllers(application=DesktopEditorApplication())
    errors = []
    controllers.session.events.errorOccurred.connect(errors.append)
    try:
        controllers.session.lifecycle.create_and_open(tmp_path, "Retry external updates")
        project = controllers.session.state.binding.require_current()
        original_reload = project.reload_external_changes
        calls = 0

        def fail_once() -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("temporary snapshot failure")
            original_reload()

        monkeypatch.setattr(project, "reload_external_changes", fail_once)
        _execute_cli_request(_request(
            "timeline.track.add", project=str(project.project_dir), request_id="retry-external-track",
            base_revision=project.content_revision(), arguments={
                "sequence_id": project.get_project().main_sequence_id,
                "kind": "video", "name": "Recovered automatically",
            },
        ))
        model = controllers.timeline_view.tracksModel
        qtbot.waitUntil(
            lambda: "Recovered automatically" in {model.get(row)["name"] for row in range(model.rowCount())},
            timeout=5000,
        )
        assert calls == 2
        assert len(errors) == 1 and "将自动重试" in errors[0]
    finally:
        controllers.shutdown()
        shutdown_sync_service()
        controllers.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def test_external_project_update_follows_draft_release_without_a_focus_change(tmp_path: Path, qtbot) -> None:
    controllers = EditorControllers(application=DesktopEditorApplication())
    try:
        controllers.session.lifecycle.create_and_open(tmp_path, "Protected draft")
        project = controllers.session.state.binding.require_current()
        notifications = []
        controllers.workspace.projectStateChanged.connect(lambda: notifications.append(True))
        controllers.workspace_project.beginCollaborationDraft("/project/name")
        _execute_cli_request(_request(
            "project.rename", project=str(project.project_dir), request_id="rename-under-draft",
            base_revision=project.content_revision(), arguments={"name": "Updated while editing"},
        ))
        qtbot.waitUntil(lambda: bool(controllers.session.lifecycle._deferred_events), timeout=5000)
        assert controllers.workspace_project.hasCollaborationDraft("/project/name") is True
        assert notifications == []
        controllers.workspace_project.discardCollaborationDraft("/project/name")
        qtbot.waitUntil(lambda: not controllers.session.lifecycle._deferred_events, timeout=5000)
        assert notifications
        assert controllers.workspace.projectName == "Updated while editing"
        assert controllers.session.lifecycle._pending_projection is None
    finally:
        controllers.shutdown()
        shutdown_sync_service()
        controllers.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def test_desktop_runtime_tool_call_crosses_the_real_service_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "MEDIAFLOW_SERVICE_STATE_DIR",
        str(tmp_path / "service-state"),
    )
    monkeypatch.setenv("MEDIAFLOW_PROJECT_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("MEDIAFLOW_MEDIA_ROOT", str(tmp_path / "media"))
    application = DesktopEditorApplication()
    progress = []
    try:
        result = application.run_runtime_tool("inspect", progress=progress.append)
        assert isinstance(result, dict)
        assert [item.message_code for item in progress] == ["runtime_service_operation"]
        status = call_sync("service.status", start_if_needed=False)
        assert status["active_runtime_operation"] is None
    finally:
        application.close_client_transport()
        call_sync("service.shutdown", {"force": True}, start_if_needed=False)


def test_desktop_session_refs_release_only_the_registered_last_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service_state = tmp_path / "service-state"
    monkeypatch.setenv("MEDIAFLOW_SERVICE_STATE_DIR", str(service_state))
    monkeypatch.setenv("MEDIAFLOW_PROJECT_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("MEDIAFLOW_MEDIA_ROOT", str(tmp_path / "media"))
    first_application = DesktopEditorApplication()
    second_application = DesktopEditorApplication()
    first = first_application.create_project(
        tmp_path / "shared-desktop-project",
        "Shared Desktop Project",
    )
    second = second_application.open_project(first.project_dir)
    try:
        call_sync(
            "project.close",
            {
                "project": str(first.project_dir),
                "client_id": "desktop-client-that-never-opened-this-project",
            },
        )
        document = first.get_project()
        first.timeline(document.main_sequence_id).add_track(
            TrackKind.VIDEO,
            "First client remains connected",
        )
        first_timeline = first.timeline(document.main_sequence_id)
        with monkeypatch.context() as isolated:
            isolated.setattr(
                desktop_proxy_module,
                "call_sync",
                lambda *_args, **_kwargs: (_ for _ in ()).throw(
                    AssertionError("history cache performed an extra RPC")
                ),
            )
            assert first_timeline.can_undo is True
            assert first_timeline.can_redo is False

        first.close()
        second.timeline(document.main_sequence_id).add_track(
            TrackKind.AUDIO,
            "Second client remains connected",
        )
        names = {track.name for track in second.timeline(document.main_sequence_id).state.tracks}
        assert names >= {
            "First client remains connected",
            "Second client remains connected",
        }
    finally:
        first.close()
        second.close()
        with ProjectRepository.open(
            tmp_path / "shared-desktop-project",
            writable=True,
        ):
            pass
        call_sync("service.shutdown", start_if_needed=False)


def test_existing_desktop_subscription_recovers_its_workspace_after_service_restart(tmp_path: Path) -> None:
    application = DesktopEditorApplication()
    project = application.create_project(tmp_path / "Reconnect", "Reconnect")
    observed = []
    token = project.subscribe_project_events(observed.append, include_snapshot=False)
    workspace_id = application.workspace_session_id
    try:
        previous_pid = call_sync("system.hello")["pid"]
        shutdown_sync_service()
        assert call_sync("system.hello")["pid"] != previous_pid
        deadline = time.monotonic() + 15
        while True:
            workspaces = call_sync("workspace.list")["workspaces"]
            if any(item["workspace_session_id"] == workspace_id for item in workspaces):
                break
            assert time.monotonic() < deadline, "The existing desktop event stream did not reconnect"
            time.sleep(.02)
        assert call_sync("service.status")["desktop_client_count"] == 1
        document = project.get_project()
        reply = execute_sync(_request(
            "timeline.track.add", project=str(project.project_dir), request_id="after-restart-agent-edit",
            base_revision=project.content_revision(),
            arguments={"sequence_id": document.main_sequence_id, "kind": "video", "name": "After restart"},
        ))
        deadline = time.monotonic() + 5
        while not any(event.request_id == "after-restart-agent-edit" for event in observed):
            assert time.monotonic() < deadline, "The reconnected desktop missed a committed project event"
            time.sleep(.02)
        assert project.known_content_revision == reply["project_revision"]
        assert any(
            track.name == "After restart"
            for track in project.timeline(document.main_sequence_id).state.tracks
        )
    finally:
        project.unsubscribe_project_events(token)
        project.close()
        application.close_client_transport()
        shutdown_sync_service()


def test_web_edit_history_survives_restart_for_single_and_batch_edits(tmp_path: Path) -> None:
    application = DesktopEditorApplication()
    project = application.create_project(tmp_path / "Web history", "Web history")
    project_path = project.project_dir
    try:
        starter = Path(__file__).resolve().parents[2] / "fixtures/editable-media-v6"
        asset = project.import_web_package(starter)
        sequence_id = project.get_project().main_sequence_id
        timeline = project.timeline(sequence_id)
        track = timeline.add_track(TrackKind.VIDEO, "Web")
        clip = timeline.add_clip(
            track_id=track.id, asset_id=asset.id, timeline_start=0, source_in=0, duration=30,
        )
        before = project.get_web_clip(clip.id)
        common = {"sequence_id": sequence_id, "clip_id": clip.id, "parameter_id": "spring_strength"}
        changed = execute_sync(_request(
            "web.clip.parameter.update", project=str(project_path), request_id="web-single-edit",
            base_revision=project.content_revision(), arguments={**common, "value": 0.8},
        ))
        history_items = call_sync("history.list", {"project": str(project_path)})["items"]
        assert history_items[-1]["id"] == "web-single-edit"
        assert all(path.startswith(f"/web/clips/{clip.id}/") for path in changed["event"]["write_set"])
        batch = call_sync("operation.execute_batch", {
            "batch_id": "web-batch-edit", "label": "Web parameter and animation",
            "requests": [
                _request(
                    "web.clip.parameter.update", project=str(project_path), request_id="web-batch-parameter",
                    base_revision=changed["project_revision"], arguments={**common, "value": 0.6},
                ),
                _request(
                    "web.clip.parameter.keyframe.set", project=str(project_path),
                    request_id="web-batch-keyframe",
                    base_revision=changed["project_revision"],
                    arguments={**common, "scene_id": "opening", "time_ms": 500, "value": 0.7},
                ),
            ],
        })
        after = project.get_web_clip(clip.id)
        assert after.parameters["spring_strength"] == 0.6
        assert after.scenes["opening"].parameter_animations["spring_strength"].keyframes[0].value == 0.7
        assert batch["event"]["undo_group_id"] == "web-batch-edit"
        project.close()
        application.close_client_transport()
        shutdown_sync_service()
        application = DesktopEditorApplication()
        project = application.open_project(project_path)

        def history(action: str, request_id: str) -> None:
            call_sync(f"history.{action}", {
                "project": str(project_path), "request_id": request_id,
                "base_revision": project.content_revision(),
                "actor": _request("web.clip.get", request_id="actor")["actor"],
            })

        history("undo", "undo-web-batch")
        restored = project.get_web_clip(clip.id)
        assert restored.parameters["spring_strength"] == 0.8
        assert restored.scenes == before.scenes
        history("undo", "undo-web-single")
        restored = project.get_web_clip(clip.id)
        assert restored.parameters == before.parameters
        assert restored.scenes == before.scenes
        history("redo", "redo-web-single")
        history("redo", "redo-web-batch")
        restored = project.get_web_clip(clip.id)
        assert restored.parameters == after.parameters
        assert restored.scenes == after.scenes
    finally:
        project.close()
        application.close_client_transport()
        shutdown_sync_service()
