"""Every MCP tool must declare accurate ToolAnnotations so clients can
distinguish safe read-only calls from mutating/destructive ones."""

from vsphere_mcp_server import server

# name → (destructiveHint, idempotentHint) for every tool that mutates
# vSphere state. Everything not listed here must be read-only.
MUTATING = {
    "power_on_vm": (False, True),
    "power_off_vm": (False, True),
    "bulk_power_operations": (True, False),   # includes 'restart'
    "create_vm_snapshot": (False, False),     # each call adds a snapshot
    "delete_vm_snapshot": (True, True),
    "revert_vm_snapshot": (True, True),
    "delete_vm": (True, True),
    "modify_vm_resources": (True, True),
    "bulk_delete_vms": (True, True),
    "force_power_off_vm": (True, True),       # hard off, data-loss risk
    "clone_vm": (False, False),               # each call adds a clone
}


def _tools():
    tools = server.mcp._tool_manager.list_tools()
    assert tools, "no tools registered"
    return tools


def test_mutating_map_matches_registered_tools():
    names = {tool.name for tool in _tools()}
    assert MUTATING.keys() <= names, MUTATING.keys() - names


def test_every_tool_declares_annotations_with_closed_world():
    for tool in _tools():
        assert tool.annotations is not None, tool.name
        assert tool.annotations.readOnlyHint is not None, tool.name
        # All tools talk to one configured vCenter — a closed domain.
        assert tool.annotations.openWorldHint is False, tool.name


def test_read_only_tools_are_marked_read_only():
    for tool in _tools():
        if tool.name not in MUTATING:
            assert tool.annotations is not None, tool.name
            assert tool.annotations.readOnlyHint is True, tool.name


def test_tag_tools_are_registered_read_only():
    by_name = {tool.name: tool for tool in _tools()}
    for name in ("list_tag_categories", "list_tags", "get_vm_tags", "list_vms_by_tag"):
        assert by_name[name].annotations.readOnlyHint is True


def test_tag_query_uses_selected_host_and_closes_on_error(monkeypatch):
    from unittest.mock import Mock

    client = Mock()
    client.get.side_effect = ConnectionError("403 Forbidden")
    factory = Mock(return_value=client)
    monkeypatch.setattr(server, "VSphereClient", factory)
    result = server.list_tag_categories(hostname="vc.example.test")
    factory.assert_called_once_with("vc.example.test")
    client.close.assert_called_once_with()
    assert "403" in result


def test_tag_query_defaults_to_configured_host(monkeypatch):
    import json
    from unittest.mock import Mock

    client = Mock()
    client.get.return_value = {"value": []}
    monkeypatch.setenv("VCENTER_HOST", "default.example.test")
    monkeypatch.setattr(server, "VSphereClient", Mock(return_value=client))
    assert json.loads(server.list_tag_categories()) == {
        "vcenter": "default.example.test", "result": []}
    client.close.assert_called_once_with()


def test_mutating_tools_declare_destructive_and_idempotent_hints():
    by_name = {tool.name: tool for tool in _tools()}
    for name, (destructive, idempotent) in MUTATING.items():
        annotations = by_name[name].annotations
        assert annotations is not None, name
        assert annotations.readOnlyHint is False, name
        assert annotations.destructiveHint is destructive, name
        assert annotations.idempotentHint is idempotent, name


def test_disabled_tools_are_not_registered(monkeypatch):
    import importlib

    monkeypatch.setenv("DISABLED_TOOLS", " delete_vm, revert_vm_snapshot ,get_vm_tags,typo_tool")
    try:
        reloaded = importlib.reload(server)
        names = {tool.name for tool in reloaded.mcp._tool_manager.list_tools()}
        assert "delete_vm" not in names
        assert "revert_vm_snapshot" not in names
        assert "get_vm_tags" not in names
        assert "list_tags" in names
        assert "list_vms" in names
        assert reloaded._DISABLED_TOOLS - reloaded._ALL_TOOL_NAMES == {"typo_tool"}
    finally:
        monkeypatch.delenv("DISABLED_TOOLS")
        importlib.reload(server)
