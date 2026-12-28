"""VMware Tools and Changed Block Tracking (CBT) checks."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pyVmomi import vim

from vsphere_mcp_server import inventory, server
from vsphere_mcp_server.inventory import VM_FIELDS, FilterCondition

dev = vim.vm.device


def _disk(key, controller, unit):
    return dev.VirtualDisk(
        key=key, controllerKey=controller, unitNumber=unit,
        deviceInfo=vim.Description(label=f"Hard disk {key}", summary=""))


def _props(vm_flag=True, extra=None, devices=None, tools="guestToolsCurrent"):
    if devices is None:
        devices = [dev.ParaVirtualSCSIController(key=1000, busNumber=0),
                   _disk(1, 1000, 0), _disk(2, 1000, 1)]
    options = [vim.option.OptionValue(key=k, value=v)
               for k, v in (extra or {}).items()]
    return {"config.changeTrackingEnabled": vm_flag,
            "config.extraConfig": options,
            "config.hardware.device": devices,
            "guest.toolsVersionStatus2": tools}


BOTH = {"scsi0:0.ctkEnabled": "TRUE", "scsi0:1.ctkEnabled": "true"}


def _get(field, props):
    return VM_FIELDS[field]["extract"](props, {})


@pytest.mark.parametrize("vm_flag, extra, expected", [
    (True, BOTH, "enabled"),
    (True, {"scsi0:0.ctkEnabled": "TRUE"}, "partial"),
    (True, {**BOTH, "scsi0:1.ctkEnabled": "FALSE"}, "partial"),
    (True, {}, "partial"),
    (False, BOTH, "partial"),
    (False, {}, "disabled"),
    (None, BOTH, None),
])
def test_cbt_status(vm_flag, extra, expected):
    assert _get("cbt_status", _props(vm_flag, extra)) == expected


def test_disk_lists():
    props = _props(extra={"scsi0:0.ctkEnabled": "TRUE"})
    assert _get("cbt_enabled_disks", props) == ["scsi0:0"]
    assert _get("cbt_disabled_disks", props) == ["scsi0:1"]


@pytest.mark.parametrize("missing", ["config.extraConfig", "config.hardware.device"])
def test_unreadable_config_is_unknown_not_disabled(missing):
    props = _props(extra=BOTH)
    del props[missing]
    assert _get("cbt_status", props) is None
    assert _get("cbt_disabled_disks", props) is None


@pytest.mark.parametrize("controller, address", [
    (dev.VirtualLsiLogicSASController(key=9, busNumber=1), "scsi1:3"),
    (dev.VirtualAHCIController(key=9, busNumber=0), "sata0:3"),
    (dev.VirtualNVMEController(key=9, busNumber=2), "nvme2:3"),
    (dev.VirtualIDEController(key=9, busNumber=0), "ide0:3"),
])
def test_disk_address_per_controller_type(controller, address):
    props = _props(extra={f"{address}.ctkEnabled": "TRUE"},
                   devices=[_disk(1, 9, 3), controller])
    assert _get("cbt_enabled_disks", props) == [address]


@pytest.mark.parametrize("status2, legacy, expected", [
    ("guestToolsCurrent", None, True),
    ("guestToolsUnmanaged", None, True),  # open-vm-tools
    ("guestToolsNotInstalled", None, False),
    (None, "toolsNotRunning", True),
    (None, "toolsNotInstalled", False),
    (None, None, None),
])
def test_tools_installed(status2, legacy, expected):
    assert _get("tools_installed", {"guest.toolsVersionStatus2": status2,
                                    "guest.toolsStatus": legacy}) is expected


@pytest.fixture
def fleet(monkeypatch):
    vms = {
        "good": _props(extra=BOTH),
        "half": _props(extra={"scsi0:0.ctkEnabled": "TRUE"}),
        "no-tools": _props(extra=BOTH, tools="guestToolsNotInstalled"),
        "unreadable": {},
    }
    pairs = [(SimpleNamespace(_moId=f"vm-{i}"), {"name": name, **props})
             for i, (name, props) in enumerate(vms.items())]
    requested = {}

    def collect(client, vim_type, path_specs, container=None):
        requested.update(path_specs)
        return [(obj, {k: v for k, v in props.items()
                       if k in path_specs[vim_type]}) for obj, props in pairs]
    monkeypatch.setattr(inventory, "_collect", collect)
    client = Mock()
    monkeypatch.setenv("VCENTER_ALLOWED_HOSTS", "vc")
    monkeypatch.setattr(server, "PyVmomiClient", Mock(return_value=client))
    return SimpleNamespace(client=client, requested=requested)


def test_fleet_report(fleet):
    out = server.check_vm_tools_and_cbt(hostname="vc", all_vms=True)
    assert "True: 2 (50.0%)" in out          # tools_installed
    assert "enabled: 2 (50.0%)" in out       # cbt_status
    assert "Matched 4 of 4 VMs" in out
    fleet.client.close.assert_called_once_with()


def test_fleet_only_issues_keeps_unreadable_vms(fleet):
    out = server.check_vm_tools_and_cbt(
        hostname="vc", all_vms=True, only_issues=True)
    assert "Matched 3 of 4 VMs" in out
    assert "• good" not in out
    for name in ("half", "no-tools", "unreadable"):
        assert f"• {name}" in out


def test_fields_work_in_list_vms(fleet):
    out = server.list_vms(
        hostname="vc", fields=["name", "cbt_disabled_disks"],
        filters=[FilterCondition(field="cbt_status", op="eq", value="partial")])
    assert "Matched 1 of 4 VMs" in out
    assert "• half — cbt_disabled_disks: scsi0:1" in out


def test_plain_listing_does_not_fetch_extra_config(fleet):
    server.list_vms(hostname="vc", fields=["name"])
    assert "config.extraConfig" not in fleet.requested[vim.VirtualMachine]


def _vm(config=None, guest=None):
    return SimpleNamespace(name="web", _moId="vm-1", config=config, guest=guest)


def test_single_vm_detail(fleet, monkeypatch):
    props = _props(extra={"scsi0:0.ctkEnabled": "TRUE"})
    vm = _vm(
        SimpleNamespace(
            changeTrackingEnabled=True, extraConfig=props["config.extraConfig"],
            hardware=SimpleNamespace(device=props["config.hardware.device"])),
        vim.vm.GuestInfo(toolsVersionStatus2="guestToolsCurrent",
                         toolsRunningStatus="guestToolsRunning"))
    monkeypatch.setattr(server, "find_object", lambda *a: (vm, None))
    out = server.check_vm_tools_and_cbt(vm_id="web", hostname="vc")
    assert "Tools installed: True" in out
    assert "CBT status: partial" in out
    assert "\nctkEnabled = True" in out
    assert "scsi0:0.ctkEnabled = True" in out
    assert "scsi0:1.ctkEnabled = False" in out


def test_single_vm_without_config_is_unknown(fleet, monkeypatch):
    monkeypatch.setattr(server, "find_object", lambda *a: (_vm(), None))
    out = server.check_vm_tools_and_cbt(vm_id="web", hostname="vc")
    assert "Tools installed: unknown" in out
    assert "CBT status: unknown" in out


def test_unknown_vm_and_connection_errors(fleet, monkeypatch):
    assert "not found" in server.check_vm_tools_and_cbt(vm_id="nope", hostname="vc")
    monkeypatch.setattr(server, "PyVmomiClient",
                        Mock(side_effect=ConnectionError("Connection refused")))
    assert "Connection failed" in server.check_vm_tools_and_cbt(vm_id="web", hostname="vc")


@pytest.mark.parametrize("kwargs", [
    {}, {"vm_id": " "}, {"vm_id": []}, {"only_issues": True},
    {"vm_id": "web", "all_vms": True},
])
def test_never_scans_all_vms_by_accident(fleet, kwargs):
    out = server.check_vm_tools_and_cbt(hostname="vc", **kwargs)
    assert out.startswith("Error:")
    server.PyVmomiClient.assert_not_called()


def test_several_vms_checks_only_those_and_reports_missing(fleet, monkeypatch):
    vms = {"web": _vm(), "vm-1": _vm()}
    asked = []

    def find(client, object_type, ident, prefix):
        asked.append(ident)
        return vms.get(ident), None if ident in vms else f"'{ident}' not found"
    monkeypatch.setattr(server, "find_object", find)
    out = server.check_vm_tools_and_cbt(
        vm_id=["web", "typo", " web ", "vm-1"], hostname="vc")
    assert asked == ["web", "typo", "vm-1"]
    assert out.count("VMware Tools and CBT for VM") == 2
    assert "'typo' not found" in out
    fleet.client.close.assert_called_once_with()
