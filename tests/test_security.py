"""Access control on the HTTP transport, and where credentials may be sent."""

import inspect

import pytest
import requests
import uvicorn
from starlette.testclient import TestClient

from vsphere_mcp_server import (pyvmomi_client, server, soap_client,
                                vsphere_client)
from vsphere_mcp_server.credentials import resolve_vcenter_host
from vsphere_mcp_server.identifiers import url_part

CLIENTS = [vsphere_client.VSphereClient, pyvmomi_client.PyVmomiClient,
           soap_client.SoapClient]


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for name in ("VCENTER_ALLOWED_HOSTS", "MCP_AUTH_TOKEN", "SERVER_HOST",
                 "SERVER_PORT", "MCP_TRANSPORT", "INSECURE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VCENTER_HOST", "vc.example.test")
    monkeypatch.setenv("VCENTER_USER", "user")
    monkeypatch.setenv("VCENTER_PASSWORD", "secret")


# ── hostname allow-list ──────────────────────────────────────────

def test_default_and_listed_hosts_resolve_to_configured_spelling(monkeypatch):
    monkeypatch.setenv("VCENTER_ALLOWED_HOSTS", " vc2.example.test , ")
    assert resolve_vcenter_host() == "vc.example.test"
    assert resolve_vcenter_host("") == "vc.example.test"
    assert resolve_vcenter_host("VC.example.test") == "vc.example.test"
    assert resolve_vcenter_host("vc2.example.test") == "vc2.example.test"


@pytest.mark.parametrize("client", CLIENTS)
@pytest.mark.parametrize("host", [
    "evil.test", "vc.example.test@evil.test", "evil.test/vc.example.test",
    "vc.example.test:8443", "vc.example.test.evil.test", "evil.test#vc.example.test",
])
def test_clients_refuse_unlisted_hosts(client, host):
    with pytest.raises(ValueError, match="not allowed"):
        client(host)


def test_no_tool_connects_to_an_unlisted_host(monkeypatch):
    """Call every registered tool with a foreign hostname."""
    def fail(*args, **kwargs):
        raise AssertionError("connection attempted")

    monkeypatch.setattr("requests.Session.request", fail)
    monkeypatch.setattr(pyvmomi_client, "SmartConnect", fail)
    monkeypatch.setattr(soap_client, "SmartConnect", fail)

    samples = {int: 1, bool: True}
    checked = 0
    for tool in server.mcp._tool_manager.list_tools():
        params = inspect.signature(tool.fn).parameters
        assert "hostname" in params, tool.name
        kwargs = {}
        for name, param in params.items():
            if param.default is inspect.Parameter.empty:
                is_list = "List" in str(param.annotation)
                kwargs[name] = ["x"] if is_list else samples.get(param.annotation, "x")
        if "confirm" in params:
            kwargs["confirm"] = True
        if tool.name == "bulk_power_operations":
            kwargs["operation"] = "on"
        if tool.name == "get_host_details":
            kwargs["host_id"] = "host-1"
        if tool.name == "modify_vm_resources":
            kwargs["cpu_count"] = 1
        kwargs["hostname"] = "evil.test"
        try:
            result = tool.fn(**kwargs)
        except ValueError as e:
            result = str(e)
        assert "not allowed" in result, (tool.name, result)
        checked += 1
    assert checked == len(server._ALL_TOOL_NAMES)


# ── REST paths built from caller-supplied IDs ────────────────────

# The bulk tools are absent: they look VMs up by name and use vCenter's own ID.
REST_CALLS = [
    ("get_vm_details", {"vm_id": "vm-{}"}, "vcenter/vm/"),
    ("power_on_vm", {"vm_id": "{}"}, "vcenter/vm/"),
    ("power_off_vm", {"vm_id": "{}"}, "vcenter/vm/"),
    ("force_power_off_vm", {"vm_id": "vm-{}", "confirm": True}, "vcenter/vm/"),
    ("delete_vm", {"vm_id": "vm-{}", "confirm": True}, "vcenter/vm/"),
    ("modify_vm_resources", {"vm_id": "vm-{}", "cpu_count": 1, "confirm": True}, "vcenter/vm/"),
    ("get_datacenter_details", {"datacenter_id": "datacenter-{}"}, "vcenter/datacenter/"),
    ("get_datastore_details", {"datastore_id": "datastore-{}"}, "vcenter/datastore/"),
    ("get_folder_details", {"folder_id": "group-{}"}, "vcenter/folder/"),
    ("get_network_details", {"network_id": "network-{}"}, "vcenter/network/"),
    ("list_folders", {"folder_type": "{}"}, "vcenter/folder?filter.type="),
]


@pytest.mark.parametrize("payload", ["1/power/stop?x=", "1/../../../appliance/x",
                                     "../../appliance/x", "1#f", "1&a=b"])
@pytest.mark.parametrize("tool,kwargs,prefix", REST_CALLS, ids=[c[0] for c in REST_CALLS])
def test_ids_cannot_change_the_rest_endpoint(monkeypatch, tool, kwargs, prefix, payload):
    """A valid ID reaches the tool's endpoint; a crafted one is never sent."""
    sent = []

    def send(self, request, **_):
        sent.append(request.url)
        response = requests.Response()
        response.status_code = 200
        is_login = request.url.endswith("/cis/session")
        response._content = b'{"value": "session"}' if is_login else b'{"value": {}}'
        response.url, response.request = request.url, request
        return response

    monkeypatch.setattr("requests.adapters.HTTPAdapter.send", send)

    def call(value):
        sent.clear()
        result = getattr(server, tool)(**{
            k: v.format(value) if isinstance(v, str) else v for k, v in kwargs.items()})
        # Login/logout and the fixed inventory listing carry no caller input.
        return result, [u for u in sent
                        if not u.endswith(("/cis/session", "/vcenter/vm"))]

    _, urls = call("1001")
    assert urls and all(prefix in u and "1001" in u for u in urls), sent
    result, urls = call(payload)
    assert urls == []
    assert "invalid vSphere identifier" in result


@pytest.mark.parametrize("value", ["", ".", "..", "vm-1\n", "vm-1%2Fx", "a b"])
def test_malformed_identifiers_are_refused(value):
    with pytest.raises(ValueError):
        url_part(value)


# ── TLS verification ─────────────────────────────────────────────

@pytest.mark.parametrize("module,client", [
    (pyvmomi_client, pyvmomi_client.PyVmomiClient),
    (soap_client, soap_client.SoapClient),
])
@pytest.mark.parametrize("insecure", [True, False])
def test_soap_clients_honour_insecure(monkeypatch, module, client, insecure):
    import ssl

    seen = {}
    monkeypatch.setattr(module, "SmartConnect", lambda **kw: seen.update(kw))
    monkeypatch.setenv("INSECURE", str(insecure))
    client().connect()
    ctx = seen["sslContext"] or ssl.create_default_context()
    assert (ctx.verify_mode == ssl.CERT_NONE) is insecure


# ── HTTP access control ──────────────────────────────────────────

def _status(client_host="127.0.0.1", host="127.0.0.1:8000", auth=None):
    headers = {"Host": host}
    if auth:
        headers["Authorization"] = auth
    client = TestClient(server._build_http_app(), client=(client_host, 5000))
    # An unknown path: 404 means the request got past the middleware.
    return client.get("/nope", headers=headers).status_code


def test_token_is_enforced(monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", "t0ken")
    assert _status() == 401
    assert _status(auth="Bearer wrong") == 401
    assert _status(auth="Bearer t\u00f6ken".encode("latin-1")) == 401
    assert _status("10.0.0.5", "mcp.example.test", "Bearer t0ken") == 404


def test_without_token_only_local_requests_pass():
    assert _status() == 404
    assert _status("::1", "[::1]:8000") == 404
    assert _status("10.0.0.5") == 403
    assert _status(host="rebind.evil.test:8000") == 403


def _run_main(monkeypatch):
    started = []
    monkeypatch.setattr(uvicorn.Server, "run",
                        lambda self: started.append(self.config.host))
    server.main()
    return started


@pytest.mark.parametrize("token", ["", "  "])
@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.10"])
def test_refuses_public_bind_without_token(monkeypatch, capsys, host, token):
    monkeypatch.setenv("SERVER_HOST", host)
    monkeypatch.setenv("MCP_AUTH_TOKEN", token)
    with pytest.raises(SystemExit) as exc:
        _run_main(monkeypatch)
    assert exc.value.code == 1
    assert "MCP_AUTH_TOKEN" in capsys.readouterr().err


def test_default_bind_is_loopback(monkeypatch):
    assert _run_main(monkeypatch) == ["127.0.0.1"]


def test_public_bind_with_token_starts(monkeypatch):
    monkeypatch.setenv("SERVER_HOST", "0.0.0.0")
    monkeypatch.setenv("MCP_AUTH_TOKEN", "t0ken")
    assert _run_main(monkeypatch) == ["0.0.0.0"]
