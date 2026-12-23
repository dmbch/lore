"""Tests for lore.server: the fastmcp-run composition root."""

import os
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest
from fastmcp import Client, FastMCP
from mcp.types import Tool
from starlette.testclient import TestClient

from lore.config import LoreSettings, load_settings
from lore.domain import StorageError
from lore.providers import resolve_dimensions
from lore.repositories import (
    AttestationRecord,
    RepositoryPool,
    RequestRecord,
    connect,
    generate_id,
    run_migrations,
)

_COMPLETE_TOML = Path(__file__).parent / "fixtures" / "lore_complete.toml"

_SEEDED_AT = 1_700_000_000

# Apply the opt-in ``reset_telemetry`` fixture (tests/conftest.py) to every
# test in this module: the factory tests call ``server()``, whose
# ``configure_telemetry()`` once-only guard would otherwise trip on the
# second test in the run.
pytestmark = pytest.mark.usefixtures("reset_telemetry")


def _model_visible(tools: list[Tool]) -> list[str]:
    """Names of the tools a host may show the model.

    The MCP Apps spec leaves the filtering to the host: a tool whose
    ``_meta.ui.visibility`` omits ``"model"`` is app-only, and a tool that
    declares no visibility is visible to both.
    """
    return [
        tool.name
        for tool in tools
        if "model" in (tool.meta or {}).get("ui", {}).get("visibility", ["model", "app"])
    ]


def _tool_references(tree: object) -> list[str]:
    """The tool named by every tool-call action under ``tree``, depth first."""
    if isinstance(tree, dict):
        node = cast("dict[str, object]", tree)
        own = [str(node["tool"])] if node.get("action") == "toolCall" else []
        return own + [name for value in node.values() for name in _tool_references(value)]
    if isinstance(tree, list):
        return [name for item in cast("list[object]", tree) for name in _tool_references(item)]
    return []


def _settings_for(db_path: Path) -> LoreSettings:
    env = {"DATABASE_URL": f"sqlite:///{db_path}"}
    with patch.dict(os.environ, env, clear=True):
        return load_settings(toml_path=_COMPLETE_TOML)


async def test_system_yields_wired_orchestrator(tmp_path: Path) -> None:
    from lore.orchestrator import Orchestrator
    from lore.server import system

    settings = _settings_for(tmp_path / "test.db")
    async with system(settings) as orchestrator:
        assert isinstance(orchestrator, Orchestrator)


async def test_ready_check_passes_inside_scope_and_raises_after(tmp_path: Path) -> None:
    """``_check_ready`` passes while the pool is live and raises after exit,
    so ``/ready`` answers 200 only inside the lifespan scope.
    """
    from lore.repositories import PoolCell
    from lore.server import _check_ready, system  # pyright: ignore[reportPrivateUsage]

    settings = _settings_for(tmp_path / "test.db")
    pool_cell = PoolCell()
    async with system(settings, pool_cell=pool_cell):
        await _check_ready(pool_cell)

    with pytest.raises(StorageError):
        await _check_ready(pool_cell)


async def test_ready_check_before_start_raises_storage_error() -> None:
    """A fresh cell answers not-ready: the /ready-503 shape before startup."""
    from lore.repositories import PoolCell
    from lore.server import _check_ready  # pyright: ignore[reportPrivateUsage]

    with pytest.raises(StorageError):
        await _check_ready(PoolCell())


async def test_system_fills_pool_cell_inside_scope(tmp_path: Path) -> None:
    """``pool_cell.pool`` is live inside the lifespan and cleared after exit,
    so OAuth token storage never reaches a dead pool.
    """
    from lore.repositories import PoolCell
    from lore.server import system

    settings = _settings_for(tmp_path / "test.db")
    pool_cell = PoolCell()
    async with system(settings, pool_cell=pool_cell):
        assert pool_cell.pool is not None

    assert pool_cell.pool is None


async def test_system_clears_pool_cell_on_caller_exception(tmp_path: Path) -> None:
    """The cell is cleared on the exception exit, mirroring the probe cell."""
    from lore.repositories import PoolCell
    from lore.server import system

    settings = _settings_for(tmp_path / "test.db")
    pool_cell = PoolCell()
    with pytest.raises(RuntimeError, match="caller boom"):
        async with system(settings, pool_cell=pool_cell):
            assert pool_cell.pool is not None
            raise RuntimeError("caller boom")

    assert pool_cell.pool is None


async def test_system_sweeps_expired_cache_rows_on_start(tmp_path: Path) -> None:
    """The lifespan's sweep task deletes expired _cache rows right after
    connect: sediment from before a restart does not survive the boot.
    """
    import asyncio

    from lore.providers import resolve_dimensions
    from lore.repositories import PoolCell, connect, run_migrations
    from lore.server import system

    settings = _settings_for(tmp_path / "test.db")
    dim = resolve_dimensions(settings)
    run_migrations(settings=settings, embedding_dim=dim)
    seed_pool = await connect(settings)
    async with seed_pool.session() as repos:
        await repos.cache.put_entry(
            collection="mcp-oauth-transactions",
            key="stale",
            value="{}",
            created_at=0,
            expires_at=1,
        )
    await seed_pool.close()

    pool_cell = PoolCell()
    async with system(settings, pool_cell=pool_cell):
        pool = pool_cell.pool
        assert pool is not None
        for _ in range(200):
            async with pool.session() as repos:
                if (
                    await repos.cache.get_entry(collection="mcp-oauth-transactions", key="stale")
                    is None
                ):
                    break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("expired row was not swept on lifespan start")


async def test_system_sweeps_at_the_configured_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``[cache] sweep_interval`` reaches the sweep loop: the schedule is
    config, not a constant.
    """
    import asyncio

    from lore.repositories import CacheConfig
    from lore.server import system

    captured: dict[str, float] = {}

    async def fake_loop(pool: object, *, interval: float) -> None:
        captured["interval"] = interval
        await asyncio.Event().wait()

    monkeypatch.setattr("lore.server.sweep_cache_loop", fake_loop)
    settings = _settings_for(tmp_path / "test.db").model_copy(
        update={"cache": CacheConfig(sweep_interval=123.0)}
    )

    async with system(settings):
        # One yield to the event loop: the sweep task is created inside
        # system() but first runs at the next suspension point.
        await asyncio.sleep(0)

    assert captured["interval"] == 123.0


async def test_system_closes_pool_when_caller_raises(tmp_path: Path) -> None:
    """Behavioural port of the old setup test: real SQLite pool, caller
    raises inside the scope, the pool is released and the cell cleared.
    """
    from lore.repositories import PoolCell
    from lore.repositories import connect as real_connect
    from lore.server import _check_ready, system  # pyright: ignore[reportPrivateUsage]

    settings = _settings_for(tmp_path / "test.db")
    pool_cell = PoolCell()

    pool_ref: list[RepositoryPool] = []

    async def capturing_connect(settings: LoreSettings) -> RepositoryPool:
        pool = await real_connect(settings)
        pool_ref.append(pool)
        return pool

    with (
        patch("lore.server.connect", new=capturing_connect),
        pytest.raises(RuntimeError, match="caller boom"),
    ):
        async with system(settings, pool_cell=pool_cell):
            raise RuntimeError("caller boom")

    # The underlying aiosqlite connection is closed; a fresh session()
    # attempt fails the SELECT 1 guard with StorageError.
    session_cm = pool_ref[0].session()
    with pytest.raises(StorageError):
        await session_cm.__aenter__()

    # The cell is cleared on the exception exit: /ready answers 503 again.
    with pytest.raises(StorageError):
        await _check_ready(pool_cell)


async def test_server_factory_builds_fastmcp_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The no-arg factory returns a FastMCP instance whose lifespan actually
    runs: the in-memory client enters it and lists the model-facing tools.
    """
    from lore.server import server

    monkeypatch.chdir(tmp_path)
    (tmp_path / "lore.toml").write_text(_COMPLETE_TOML.read_text())
    env = {"DATABASE_URL": f"sqlite:///{tmp_path / 'test.db'}"}
    with patch.dict(os.environ, env, clear=True):
        instance = server()
        assert isinstance(instance, FastMCP)
        async with Client(instance) as client:
            tools = await client.list_tools()
        # The entire model-facing surface: app-scoped observatory tools
        # declare themselves app-only (IDEA.md's one-tool discipline,
        # survived as two).
        assert _model_visible(tools) == ["consult", "observe"]


async def test_server_factory_survives_sequential_client_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each lifespan cycle opens a fresh ``system()`` scope.

    FastMCP's lifespan manager is ref-counted and re-enterable; the
    in-memory transport cycles it per client session. A factory handing
    over a single-use CM instance would die on the second session with
    ``RuntimeError("generator didn't yield")``.
    """
    from lore.server import server

    monkeypatch.chdir(tmp_path)
    (tmp_path / "lore.toml").write_text(_COMPLETE_TOML.read_text())
    env = {"DATABASE_URL": f"sqlite:///{tmp_path / 'test.db'}"}
    with patch.dict(os.environ, env, clear=True):
        instance = server()
        for _ in range(2):
            async with Client(instance) as client:
                tools = await client.list_tools()
            assert _model_visible(tools) == ["consult", "observe"]


async def test_every_tool_reference_in_the_observe_payload_names_a_listed_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The UI can call a backend only by a name the server lists: any other
    reference fails in the host with "Unknown tool", and the list stops updating.
    """
    from lore.server import server

    monkeypatch.chdir(tmp_path)
    (tmp_path / "lore.toml").write_text(_COMPLETE_TOML.read_text())
    env = {"DATABASE_URL": f"sqlite:///{tmp_path / 'test.db'}"}
    with patch.dict(os.environ, env, clear=True):
        async with Client(server()) as client:
            listed = {tool.name for tool in await client.list_tools()}
            opened = await client.call_tool("observe", {})

    referenced = _tool_references(opened.structured_content)
    assert referenced
    assert [name for name in referenced if name not in listed] == []


async def _seed_attested_claims(settings: LoreSettings, *contents: str) -> None:
    """Store each claim with one ledger row, before any server opens the database."""
    dim = resolve_dimensions(settings)
    run_migrations(settings=settings, embedding_dim=dim)
    pool = await connect(settings)
    try:
        async with pool.transaction() as repos:
            for content in contents:
                correlation_id = generate_id()
                await repos.requests.store(
                    RequestRecord(id=correlation_id, oracle_id="sub:oracle-1", timestamp=_SEEDED_AT)
                )
                claim = await repos.hypotheses.store(
                    content=content, embedding=[1.0 / dim] * dim, created_at=_SEEDED_AT
                )
                await repos.attestations.append(
                    AttestationRecord(
                        id=generate_id(),
                        hypothesis_id=claim.id,
                        oracle_id="sub:oracle-1",
                        correlation_id=correlation_id,
                        timestamp=_SEEDED_AT,
                        t_oracle=0.5,
                        c_oracle_raw=0.5,
                        c_oracle_discounted=0.25,
                        c_herd=0.25,
                        n_oracle_prior=0,
                    )
                )
    finally:
        await pool.close()


async def test_claims_backend_echoes_the_request_it_answered_from_the_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The UI shows an answer only if its echoed window and query are the ones
    it last sent, so both must come back verbatim through the whole stack.
    """
    from lore.server import server

    monkeypatch.chdir(tmp_path)
    (tmp_path / "lore.toml").write_text(_COMPLETE_TOML.read_text())
    db_path = tmp_path / "test.db"
    await _seed_attested_claims(_settings_for(db_path), "The gateway retries twice", "Water is wet")
    env = {"DATABASE_URL": f"sqlite:///{db_path}"}
    with patch.dict(os.environ, env, clear=True):
        async with Client(server()) as client:
            request = {"since": "all", "query": " GATEWAY "}
            answer = await client.call_tool("_observe_claims", request)

    claims = answer.structured_content
    assert claims is not None
    assert {key: claims[key] for key in request} == request
    assert [row["content"] for row in claims["rows"]] == ["The gateway retries twice"]


def test_server_factory_wires_ready_probe_to_pool_lifetime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``/ready`` answers 503 before the lifespan, 200 inside, 503 after.

    Pins the factory's ``health_probe=_check_ready`` wiring: an unwired
    ``None`` probe would answer 200 unconditionally, so the pre-lifespan
    503 is the observable difference.
    """
    from lore.server import server

    monkeypatch.chdir(tmp_path)
    (tmp_path / "lore.toml").write_text(_COMPLETE_TOML.read_text())
    env = {"DATABASE_URL": f"sqlite:///{tmp_path / 'test.db'}"}
    with patch.dict(os.environ, env, clear=True):
        client = TestClient(server().http_app())
        assert client.get("/ready").status_code == 503
        with client:
            assert client.get("/ready").status_code == 200
        assert client.get("/ready").status_code == 503


def test_server_factory_wires_oauth_storage_into_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With OIDC configured, the factory hands OIDCProxy the Lore-backed,
    Fernet-wrapped client storage instead of fastmcp's local file default.

    ``OIDCProxy`` is patched because its constructor fetches the discovery
    document over the network; the assertion targets what the factory
    passed it. OIDC arrives via env (``OIDC_URL``/``BASE_URL``), the only
    channel ``load_settings`` reads it from.
    """
    from key_value.aio.wrappers.encryption.fernet import FernetEncryptionWrapper

    from lore.server import server

    monkeypatch.chdir(tmp_path)
    (tmp_path / "lore.toml").write_text(_COMPLETE_TOML.read_text())
    env = {
        "DATABASE_URL": "sqlite:///:memory:",
        "OIDC_URL": "oidc://test-client:test-secret@auth.example.com/authorize",
        "BASE_URL": "https://lore.example.com",
    }
    with (
        patch.dict(os.environ, env, clear=True),
        patch("lore.adapter._auth.OIDCProxy") as mock_proxy,
    ):
        server()
    assert isinstance(mock_proxy.call_args.kwargs["client_storage"], FernetEncryptionWrapper)


def test_server_factory_wires_session_state_into_repository_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MCP session state lands in the repository-backed store, not fastmcp's
    in-memory default: session state survives restarts in every topology,
    so no OIDC env is configured here.
    """
    from lore.repositories import LoreCacheStore
    from lore.server import server

    monkeypatch.chdir(tmp_path)
    (tmp_path / "lore.toml").write_text(_COMPLETE_TOML.read_text())
    env = {"DATABASE_URL": "sqlite:///:memory:"}
    with patch.dict(os.environ, env, clear=True):
        instance = server()
    state_storage = instance._state_storage  # pyright: ignore[reportPrivateUsage]
    assert isinstance(state_storage, LoreCacheStore)


async def test_server_factory_keeps_session_state_across_restarts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Session state written under one server process is read back by the
    next one on the same database: it lives where the ledger lives, not in
    process memory.
    """
    from fastmcp.server.dependencies import get_session
    from fastmcp.server.sessions import create_session

    from lore.orchestrator import Orchestrator
    from lore.server import server

    async def remember(value: str) -> str:
        session_id = await create_session()
        await (await get_session(session_id)).set("probe", value)
        return session_id

    async def recall(session_id: str) -> str:
        return repr(await (await get_session(session_id)).get("probe"))

    def restarted() -> FastMCP[Orchestrator]:
        instance = server()
        instance.tool(remember)
        instance.tool(recall)
        return instance

    monkeypatch.chdir(tmp_path)
    (tmp_path / "lore.toml").write_text(_COMPLETE_TOML.read_text())
    env = {"DATABASE_URL": f"sqlite:///{tmp_path / 'test.db'}"}
    # Telemetry is process-global and configures exactly once; a restart is
    # a second factory call, so it is patched out here.
    with patch.dict(os.environ, env, clear=True), patch("lore.server.configure_telemetry"):
        async with Client(restarted()) as client:
            session_id = (await client.call_tool("remember", {"value": "kept"})).data
        async with Client(restarted()) as client:
            recalled = await client.call_tool("recall", {"session_id": session_id})

    assert recalled.data == "'kept'"


def test_server_factory_emits_bootstrap_env_log_through_structlog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The bootstrap.env diagnostic event reaches the configured structlog renderer.

    The factory calls ``configure_telemetry()`` before ``load_settings()``,
    so the ``bootstrap.env`` log emitted during settings load routes through
    the installed renderer instead of being dropped at the stdlib root's
    default WARNING level.
    """
    from lore.server import server

    monkeypatch.chdir(tmp_path)
    (tmp_path / "lore.toml").write_text(_COMPLETE_TOML.read_text())
    env = {"DATABASE_URL": "sqlite:///:memory:"}
    with patch.dict(os.environ, env, clear=True):
        server()

    rendered = capsys.readouterr().err
    assert "bootstrap.env" in rendered


def test_server_factory_configures_telemetry_before_settings() -> None:
    """Pin the invariant: configure_telemetry runs before load_settings, so
    the bootstrap.env log routes through the configured structlog wrapper.
    """
    from lore.server import server

    call_order: list[str] = []

    def record_telemetry() -> None:
        call_order.append("configure_telemetry")

    def record_settings() -> LoreSettings:
        call_order.append("load_settings")
        return load_settings(toml_path=_COMPLETE_TOML)

    env = {"DATABASE_URL": "sqlite:///:memory:"}
    with (
        patch.dict(os.environ, env, clear=True),
        patch("lore.server.configure_telemetry", side_effect=record_telemetry),
        patch("lore.server.load_settings", side_effect=record_settings),
    ):
        server()

    assert call_order == ["configure_telemetry", "load_settings"]
