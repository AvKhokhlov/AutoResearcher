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
    env = os.environ.copy()
    if profile is None:
        env.pop("AUTORESEARCH_MCP_PROFILE", None)
    else:
        env["AUTORESEARCH_MCP_PROFILE"] = profile
    return StdioServerParameters(
        command=sys.executable,
        args=["-c", bootstrap, str(repo_root)],
        env=env,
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
