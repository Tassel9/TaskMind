"""内置工具。"""

from pathlib import Path

from app.sandbox import SandboxSupervisor
from app.sandbox.feed import configured_feed

from ..registry import ToolRegistry
from ..search import SearchSettings
from ._workspace import workspace_root_path
from .current_time import CurrentTimeTool
from .http_request import HttpRequestTool
from .list_files import ListFilesTool
from .read_file import ReadFileTool
from .sandbox_feed import SandboxFeedTool
from .shell import ShellCommandTool
from .web_search import WebSearchTool
from .write_file import WriteFileTool


def build_builtin_tool_registry(
    workspace_root: str | Path | None = None,
    *,
    search_settings: SearchSettings | None = None,
    sandbox_supervisor: SandboxSupervisor | None = None,
) -> ToolRegistry:
    """创建注册了全部内置工具的工具注册表。"""

    registry = ToolRegistry()
    registry.register(CurrentTimeTool())
    registry.register(ListFilesTool(workspace_root))
    registry.register(ReadFileTool(workspace_root))
    registry.register(WriteFileTool(workspace_root))
    registry.register(
        ShellCommandTool(
            workspace_root,
            sandbox_supervisor=sandbox_supervisor,
        )
    )
    feed = configured_feed()
    if feed is not None:
        registry.register(SandboxFeedTool(workspace_root_path(workspace_root), feed))
    registry.register(HttpRequestTool())
    registry.register(WebSearchTool(settings=search_settings))
    return registry

__all__ = [
    "CurrentTimeTool",
    "HttpRequestTool",
    "ListFilesTool",
    "ReadFileTool",
    "ShellCommandTool",
    "WebSearchTool",
    "WriteFileTool",
    "build_builtin_tool_registry",
]
