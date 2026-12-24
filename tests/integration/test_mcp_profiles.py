import asyncio
import os
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

pytestmark = pytest.mark.integration

RESEARCH_TOOLS = {
    "get_research_context",
    "read_memory",
    "write_memory",
    "search_experiments",
    "get_experiment",
    "get_lineage",
    "best_experiment",
    "checkout_experiment",
    "create_experiment",
    "update_experiment",
    "compare_source",
    "list_presets",
    "launch_run",
    "get_run_status",
    "get_run_logs",
    "stop_run",
    "compare_experiments",
    "query_parquet",
    "get_dashboard",
    "update_dashboard",
    "manage_dashboard",
}


def _env(profile: str | None) -> dict[str, str]:
    env = os.environ.copy()
    if profile is None:
        env.pop("AUTORESEARCH_MCP_PROFILE", None)
    else:
        env["AUTORESEARCH_MCP_PROFILE"] = profile
    return env


def _server_params(profile: str | None):
    repo_root = Path(__file__).resolve().parents[2] / "src" / "autoresearch"
    bootstrap = (
        "import importlib.util, sys\n"
        "from pathlib import Path\n"
        "root = Path(sys.argv[1])\n"
        "spec = importlib.util.spec_from_file_location(\n"
        "    'autoresearch', root / '__init__.py',\n"
        "    submodule_search_locations=[str(root)]\n"
        ")\n"
        "pkg = importlib.util.module_from_spec(spec)\n"
        "sys.modules['autoresearch'] = pkg\n"
        "spec.loader.exec_module(pkg)\n"
        "from autoresearch.mcp_server import main\n"
        "sys.exit(main())\n"
    )
    return StdioServerParameters(
        command=sys.executable,
        args=["-c", bootstrap, str(repo_root)],
        env=_env(profile),
    )


def _module_server_params(profile: str | None, env: dict[str, str] | None = None):
    src_root = Path(__file__).resolve().parents[2] / "src"
    server_env = dict(env) if env is not None else _env(profile)
    existing = server_env.get("PYTHONPATH")
    server_env["PYTHONPATH"] = (
        f"{src_root}{os.pathsep}{existing}" if existing else str(src_root)
    )
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "autoresearch.mcp_server"],
        env=server_env,
    )


async def _list_tools(profile):
    async with stdio_client(_server_params(profile)) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.list_tools()
            return session, [tool.name for tool in result.tools]


def test_mcp_research_and_full_profiles():
    async def run():
        async with stdio_client(_server_params("research")) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = [tool.name for tool in (await session.list_tools()).tools]
                assert set(tools) == RESEARCH_TOOLS
                assert len(tools) == 21
                hidden = await session.call_tool("list_runs", {"experiment_id": "x"})
                assert hidden.is_error or "error" in str(hidden).lower()
        async with stdio_client(_server_params("full")) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = [tool.name for tool in (await session.list_tools()).tools]
                assert len(tools) == 46
                assert RESEARCH_TOOLS <= set(tools)
        async with stdio_client(_server_params(None)) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = [tool.name for tool in (await session.list_tools()).tools]
                assert len(tools) == 46

    asyncio.run(run())


def test_mcp_unknown_profile_rejected():
    async def run():
        with pytest.raises(Exception):
            async with stdio_client(_server_params("bogus")) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

    asyncio.run(run())


def test_mcp_module_entrypoint_starts_server():
    async def run():
        params = _module_server_params("research")
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = [tool.name for tool in (await session.list_tools()).tools]
                assert set(tools) == RESEARCH_TOOLS

    asyncio.run(run())


def test_mcp_memory_and_task_tools_work_without_database(tmp_path):
    async def run():
        env = os.environ.copy()
        env.update(
            {
                "AUTORESEARCH_HOME": str(tmp_path / "home"),
                "AUTORESEARCH_PROJECT": "test_mcp_memory",
                "AUTORESEARCH_MCP_PROFILE": "full",
                "NEO4J_URI": "bolt://127.0.0.1:1",
            }
        )
        params = _module_server_params(None, env)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                context = await session.call_tool("get_research_context", {})
                assert not context.is_error
                written = await session.call_tool(
                    "write_memory",
                    {"path": "experiments/exp1.md", "content": "note"},
                )
                assert not written.is_error
                read = await session.call_tool(
                    "read_memory", {"path": "experiments/exp1.md"}
                )
                assert not read.is_error
                assert "note" in "".join(
                    getattr(item, "text", "") for item in read.content
                )
                added = await session.call_tool("add_task", {"title": "task"})
                assert not added.is_error
                tasks = await session.call_tool("list_tasks", {})
                assert not tasks.is_error
                assert "task" in "".join(
                    getattr(item, "text", "") for item in tasks.content
                )
                presets = await session.call_tool("list_presets", {})
                assert not presets.is_error

    asyncio.run(run())
