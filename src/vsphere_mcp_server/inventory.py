"""In-process inventory query engine: bulk property fetch, filter, count, format.

The list_* tools in server.py route through run_inventory_query() whenever the
caller supplies filters/group_by/fields. The engine fetches the needed
properties for ALL objects of a type in one PropertyCollector round-trip,
filters and aggregates in process, and returns only the result — so the
calling LLM never has to ingest the full inventory.
"""

import re
from datetime import datetime, timezone
from typing import List, Literal, Union

from pydantic import BaseModel
from pyVmomi import vim, vmodl


class FilterCondition(BaseModel):
    """One filter condition; conditions in a list are ANDed."""

    field: str
    op: Literal["eq", "ne", "contains", "not_contains",
                "gt", "gte", "lt", "lte", "in"]
    value: Union[str, int, float, bool, List[Union[str, int, float]]]


# ── Filter evaluation (pure) ─────────────────────────────────────

def _loose_eq(a, b) -> bool:
    """Equality that tolerates str/number/bool type mismatches from the LLM."""
    if isinstance(a, str) or isinstance(b, str):
        return str(a).lower() == str(b).lower()
    return a == b


_PREFIX_NUMBER = re.compile(r"[A-Za-z_-]+(\d+)")


def _numeric(value):
    """float(value), falling back to the trailing number of prefix-number
    strings like 'vmx-13' → 13.0. Returns None when not comparable.
    Bools are excluded (float(True) == 1.0): a range comparison against a
    boolean field is a nonsense query and must not silently match."""
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        if isinstance(value, str):
            match = _PREFIX_NUMBER.fullmatch(value.strip())
            if match:
                return float(match.group(1))
        return None


def _matches(value, cond: FilterCondition) -> bool:
    op, expected = cond.op, cond.value
    if isinstance(value, list):
        # Multi-value fields (e.g. a VM's networks): positive ops match if
        # ANY element matches, negative ops only if NO element matches.
        # Range ops are meaningless on a membership list.
        if op in ("ne", "not_contains"):
            return all(_matches(element, cond) for element in value)
        if op in ("eq", "contains", "in"):
            return any(_matches(element, cond) for element in value)
        return False
    if value is None:
        return op in ("ne", "not_contains")
    if op in ("eq", "ne"):
        equal = _loose_eq(value, expected)
        return equal if op == "eq" else not equal
    if op in ("contains", "not_contains"):
        hit = str(expected).lower() in str(value).lower()
        return hit if op == "contains" else not hit
    if op == "in":
        options = expected if isinstance(expected, list) else [expected]
        return any(_loose_eq(value, option) for option in options)
    left, right = _numeric(value), _numeric(expected)
    if left is None or right is None:
        return False
    return {"gt": left > right, "gte": left >= right,
            "lt": left < right, "lte": left <= right}[op]


def apply_filters(rows: list, filters: list) -> list:
    """Return the rows matching ALL conditions."""
    return [row for row in rows
            if all(_matches(row.get(c.field), c) for c in filters)]


def _scalar(value):
    """Collapse a multi-value field to one comparable value: the elements
    joined with ', ' (order preserved). Scalars pass through unchanged."""
    if isinstance(value, list):
        return ", ".join(str(element) for element in value)
    return value


def sort_rows(rows: list, sort_by: str, descending: bool = True) -> list:
    """Order rows by sort_by; rows with a missing value go last either way.

    Sorts numerically when every present value is numeric (including
    prefix-number strings like 'vmx-13'), otherwise case-insensitively
    as strings. Multi-value fields compare as their joined elements.
    """
    present = [row for row in rows if row.get(sort_by) is not None]
    absent = [row for row in rows if row.get(sort_by) is None]

    def numeric_key(row) -> float:
        value = _numeric(_scalar(row[sort_by]))
        return value if value is not None else 0.0

    def string_key(row) -> str:
        return str(_scalar(row[sort_by])).lower()

    if present and all(_numeric(_scalar(row[sort_by])) is not None
                       for row in present):
        ordered = sorted(present, key=numeric_key, reverse=descending)
    else:
        ordered = sorted(present, key=string_key, reverse=descending)
    return ordered + absent


# ── Field maps ───────────────────────────────────────────────────
# One curated dict per object type: LLM-friendly field name → which
# PropertyCollector paths to fetch and how to turn the raw values into a
# scalar. "spec_type" narrows a path to a subtype (used for DVPortgroup-only
# properties on the network view).

def _direct(path, convert=None):
    def extract(props, ctx):
        value = props.get(path)
        if value is None:
            return None
        return convert(value) if convert else value
    return {"paths": [path], "extract": extract}


def _gb(value):
    return round(value / (1024 ** 3), 1)


def _ref_id(ref):
    return getattr(ref, "_moId", None)


def _ref_list(path, resolve_type):
    """A membership field backed by a list of managed-object references
    (e.g. vm.network, host.datastore). Resolves each reference to its
    display name via the bulk ctx["ref_names"] lookup that fetch_inventory
    builds for resolve_type; unresolvable refs fall back to the moId.
    Always yields a list (empty when the object has no members)."""
    def extract(props, ctx):
        names = ctx.get("ref_names", {})
        return [names.get(_ref_id(ref)) or _ref_id(ref)
                for ref in (props.get(path) or [])]
    return {"paths": [path], "extract": extract, "resolve": resolve_type}


def _ref_count(path):
    return {"paths": [path],
            "extract": lambda props, ctx: len(props.get(path) or [])}


def _snapshot_count(node_list):
    if not node_list:
        return 0
    count = 0
    for node in node_list:
        count += 1 + _snapshot_count(getattr(node, "childSnapshotList", None))
    return count


def flatten_snapshot_tree(node_list):
    """Flatten vm.snapshot.rootSnapshotList depth-first into row dicts.

    Each row carries display values plus the live vim.vm.Snapshot managed
    object (snapshot_obj) so callers can act on it (e.g. RemoveSnapshot_Task).
    "created" is always UTC formatted as YYYY-MM-DD HH:MM:SS — vCenter
    returns tz-aware times with sub-second precision, and str() of those
    varies by environment; naive times are assumed to already be UTC.
    "created_dt" is the same instant as a tz-aware UTC datetime.
    """
    rows = []

    def walk(nodes, depth):
        for node in nodes or []:
            created = node.createTime
            if created is not None:
                created = (created.replace(tzinfo=timezone.utc)
                           if created.tzinfo is None
                           else created.astimezone(timezone.utc))
            rows.append({
                "name": node.name,
                "snapshot_id": getattr(node.snapshot, "_moId", None),
                "created": (created.strftime("%Y-%m-%d %H:%M:%S")
                            if created else None),
                "created_dt": created,
                "state": str(node.state) if node.state else None,
                "description": node.description or "",
                "quiesced": bool(node.quiesced),
                "depth": depth,
                "snapshot_obj": node.snapshot,
            })
            walk(getattr(node, "childSnapshotList", None), depth + 1)

    walk(node_list, 0)
    return rows


def match_snapshot(rows, ident):
    """Pick one snapshot row by moId (exact) or name (case-insensitive).

    Returns (row, None) on a unique match, else (None, error_message).
    """
    by_id = [r for r in rows if r["snapshot_id"] == ident]
    if by_id:
        return by_id[0], None
    by_name = [r for r in rows if (r["name"] or "").lower() == ident.lower()]
    if len(by_name) == 1:
        return by_name[0], None
    if not by_name:
        available = ", ".join(
            f"{r['name']} ({r['snapshot_id']})" for r in rows)
        return None, (f"Snapshot '{ident}' not found. "
                      f"Available snapshots: {available or '(none)'}")
    ids = ", ".join(r["snapshot_id"] for r in by_name)
    return None, (f"Snapshot name '{ident}' is ambiguous "
                  f"({len(by_name)} matches: {ids}). Use the snapshot ID.")


def _vm_host(props, ctx):
    info = ctx.get("host_info", {}).get(_ref_id(props.get("runtime.host")))
    return info.get("name") if info else None


def _vm_cluster(props, ctx):
    info = ctx.get("host_info", {}).get(_ref_id(props.get("runtime.host")))
    if not info:
        return None
    return ctx.get("cr_names", {}).get(_ref_id(info.get("parent")))


def _host_cluster(props, ctx):
    return ctx.get("cr_names", {}).get(_ref_id(props.get("parent")))


def _ds_free_pct(props, ctx):
    capacity, free = props.get("summary.capacity"), props.get("summary.freeSpace")
    if not capacity or free is None:
        return None
    return round(free / capacity * 100, 1)


def _vm_provisioned_gb(props, ctx):
    committed = props.get("summary.storage.committed")
    if committed is None:
        return None
    return _gb(committed + (props.get("summary.storage.uncommitted") or 0))


def _vm_disk_count(props, ctx):
    devices = props.get("config.hardware.device")
    if devices is None:
        return None
    return sum(1 for device in devices
               if isinstance(device, vim.vm.device.VirtualDisk))


def _tools_installed(props, ctx):
    """True/False, or None when the guest info is not readable.

    toolsVersionStatus2 is preferred: toolsStatus is deprecated. open-vm-tools
    reports guestToolsUnmanaged, which counts as installed.
    """
    status = props.get("guest.toolsVersionStatus2")
    if status:
        return str(status) != "guestToolsNotInstalled"
    status = props.get("guest.toolsStatus")
    return str(status) != "toolsNotInstalled" if status else None


_DISK_BUS_PREFIXES = (
    (vim.vm.device.VirtualSCSIController, "scsi"),
    (vim.vm.device.VirtualSATAController, "sata"),
    (vim.vm.device.VirtualNVMEController, "nvme"),
    (vim.vm.device.VirtualIDEController, "ide"),
)


def _is_true(value) -> bool:
    return str(value).strip().lower() == "true"


def cbt_disks(props):
    """Per-disk Changed Block Tracking flags, or None when not readable.

    Each virtual disk is matched to its <bus><n>:<unit>.ctkEnabled advanced
    setting (e.g. scsi0:0.ctkEnabled); a missing setting means disabled.
    """
    devices = props.get("config.hardware.device")
    extra_config = props.get("config.extraConfig")
    if devices is None or extra_config is None:
        return None
    options = {option.key.lower(): option.value for option in extra_config}
    controllers = {
        device.key: f"{prefix}{device.busNumber}"
        for device in devices
        for controller_type, prefix in _DISK_BUS_PREFIXES
        if isinstance(device, controller_type)
    }
    disks = []
    for device in devices:
        if not isinstance(device, vim.vm.device.VirtualDisk):
            continue
        bus = controllers.get(device.controllerKey, "unknown")
        address = f"{bus}:{device.unitNumber}"
        disks.append({
            "address": address,
            "label": getattr(device.deviceInfo, "label", None),
            "enabled": _is_true(options.get(f"{address}.ctkenabled")),
        })
    return disks


def _cbt_disk_list(enabled):
    def extract(props, ctx):
        disks = cbt_disks(props)
        if disks is None:
            return None
        return [d["address"] for d in disks if d["enabled"] is enabled]
    return {"paths": ["config.hardware.device", "config.extraConfig"],
            "extract": extract}


def _cbt_status(props, ctx):
    """enabled: the VM flag and every disk flag are set; disabled: none is;
    partial: anything between; None: not readable."""
    vm_flag = props.get("config.changeTrackingEnabled")
    disks = cbt_disks(props)
    if vm_flag is None or disks is None:
        return None
    flags = [vm_flag] + [disk["enabled"] for disk in disks]
    if all(flags):
        return "enabled"
    return "partial" if any(flags) else "disabled"


def _network_vlan(props, ctx):
    # Plain VLAN ID on a distributed portgroup only; trunk/PVLAN and standard
    # portgroups yield None (best-effort per spec).
    port_config = props.get("config.defaultPortConfig")
    vlan = getattr(port_config, "vlan", None)
    vlan_id = getattr(vlan, "vlanId", None)
    return vlan_id if isinstance(vlan_id, int) else None


VM_FIELDS = {
    "name": _direct("name"),
    "vm_id": {"paths": [], "extract": lambda p, c: p["_moId"]},
    "power_state": _direct("runtime.powerState", str),
    "connection_state": _direct("runtime.connectionState", str),
    "guest_os": _direct("config.guestFullName"),
    "guest_os_running": _direct("guest.guestFullName"),
    "hardware_version": _direct("config.version"),
    "cpu_count": _direct("config.hardware.numCPU"),
    "memory_mb": _direct("config.hardware.memoryMB"),
    "template": _direct("config.template"),
    "tools_status": _direct("guest.toolsStatus", str),
    "tools_version": _direct("guest.toolsVersion"),
    "tools_installed": {
        "paths": ["guest.toolsVersionStatus2", "guest.toolsStatus"],
        "extract": _tools_installed,
    },
    "tools_running_status": _direct("guest.toolsRunningStatus", str),
    "tools_version_status": _direct("guest.toolsVersionStatus2", str),
    "cbt_enabled": _direct("config.changeTrackingEnabled"),
    "cbt_status": {
        "paths": ["config.changeTrackingEnabled", "config.hardware.device",
                  "config.extraConfig"],
        "extract": _cbt_status,
    },
    "cbt_enabled_disks": _cbt_disk_list(True),
    "cbt_disabled_disks": _cbt_disk_list(False),
    "ip_address": _direct("guest.ipAddress"),
    "guest_hostname": _direct("guest.hostName"),
    "uuid": _direct("config.uuid"),
    "annotation": _direct("config.annotation"),
    "host": {"paths": ["runtime.host"], "extract": _vm_host},
    "cluster": {"paths": ["runtime.host"], "extract": _vm_cluster},
    "storage_committed_gb": _direct("summary.storage.committed", _gb),
    "storage_provisioned_gb": {
        "paths": ["summary.storage.committed", "summary.storage.uncommitted"],
        "extract": _vm_provisioned_gb,
    },
    "disk_count": {"paths": ["config.hardware.device"],
                   "extract": _vm_disk_count},
    "snapshot_count": {
        "paths": ["snapshot.rootSnapshotList"],
        "extract": lambda p, c: _snapshot_count(p.get("snapshot.rootSnapshotList")),
    },
    "boot_time": _direct("runtime.bootTime", str),
    "cpu_usage_mhz": _direct("summary.quickStats.overallCpuUsage"),
    "memory_usage_gb": _direct("summary.quickStats.hostMemoryUsage",
                               lambda v: round(v / 1024, 1)),
    "uptime_days": _direct("summary.quickStats.uptimeSeconds",
                           lambda v: round(v / 86400, 1)),
    "networks": _ref_list("network", vim.Network),
    "network_count": _ref_count("network"),
    "datastores": _ref_list("datastore", vim.Datastore),
    "datastore_count": _ref_count("datastore"),
}

HOST_FIELDS = {
    "name": _direct("name"),
    "host_id": {"paths": [], "extract": lambda p, c: p["_moId"]},
    "connection_state": _direct("runtime.connectionState", str),
    "power_state": _direct("runtime.powerState", str),
    "maintenance_mode": _direct("runtime.inMaintenanceMode"),
    "esxi_version": _direct("summary.config.product.version"),
    "build": _direct("summary.config.product.build"),
    "vendor": _direct("summary.hardware.vendor"),
    "model": _direct("summary.hardware.model"),
    "cpu_model": _direct("summary.hardware.cpuModel"),
    "cpu_cores": _direct("summary.hardware.numCpuCores"),
    "cpu_threads": _direct("summary.hardware.numCpuThreads"),
    "memory_gb": _direct("summary.hardware.memorySize", _gb),
    "cluster": {"paths": ["parent"], "extract": _host_cluster},
    "vm_count": {"paths": ["vm"], "extract": lambda p, c: len(p.get("vm") or [])},
    "cpu_usage_mhz": _direct("summary.quickStats.overallCpuUsage"),
    "memory_usage_gb": _direct("summary.quickStats.overallMemoryUsage",
                               lambda v: round(v / 1024, 1)),
    "uptime_days": _direct("summary.quickStats.uptime",
                           lambda v: round(v / 86400, 1)),
    "networks": _ref_list("network", vim.Network),
    "network_count": _ref_count("network"),
    "datastores": _ref_list("datastore", vim.Datastore),
    "datastore_count": _ref_count("datastore"),
}

DATASTORE_FIELDS = {
    "name": _direct("name"),
    "datastore_id": {"paths": [], "extract": lambda p, c: p["_moId"]},
    "type": _direct("summary.type"),
    "capacity_gb": _direct("summary.capacity", _gb),
    "free_gb": _direct("summary.freeSpace", _gb),
    "free_pct": {"paths": ["summary.capacity", "summary.freeSpace"],
                 "extract": _ds_free_pct},
    "accessible": _direct("summary.accessible"),
    "maintenance_mode": _direct("summary.maintenanceMode"),
    "vm_count": {"paths": ["vm"], "extract": lambda p, c: len(p.get("vm") or [])},
    "host_count": {"paths": ["host"], "extract": lambda p, c: len(p.get("host") or [])},
}

NETWORK_FIELDS = {
    "name": _direct("name"),
    "network_id": {"paths": [], "extract": lambda p, c: p["_moId"]},
    "type": {"paths": [], "extract": lambda p, c: p["_type"].split(".")[-1]},
    "vlan_id": {"paths": ["config.defaultPortConfig"],
                "spec_type": vim.dvs.DistributedVirtualPortgroup,
                "extract": _network_vlan},
    "vm_count": {"paths": ["vm"], "extract": lambda p, c: len(p.get("vm") or [])},
}

CLUSTER_FIELDS = {
    "name": _direct("name"),
    "cluster_id": {"paths": [], "extract": lambda p, c: p["_moId"]},
    "host_count": _direct("summary.numHosts"),
    "effective_host_count": _direct("summary.numEffectiveHosts"),
    "total_cpu_ghz": _direct("summary.totalCpu", lambda v: round(v / 1000, 1)),
    "total_memory_gb": _direct("summary.totalMemory", _gb),
    "drs_enabled": _direct("configuration.drsConfig.enabled"),
    "ha_enabled": _direct("configuration.dasConfig.enabled"),
    "overall_status": _direct("overallStatus", str),
    "networks": _ref_list("network", vim.Network),
    "network_count": _ref_count("network"),
    "datastores": _ref_list("datastore", vim.Datastore),
    "datastore_count": _ref_count("datastore"),
}


def _row_field(key):
    # Snapshot rows are built wholesale by fetch_snapshot_rows, not via
    # PropertyCollector extracts; these entries exist so validate_query
    # and the fields param work uniformly.
    def extract(props, ctx):
        return props.get(key)
    return {"paths": [], "extract": extract}


SNAPSHOT_FIELDS = {key: _row_field(key) for key in (
    "name", "snapshot_id", "vm_name", "vm_id", "created", "age_days",
    "state", "description", "quiesced", "depth", "is_current")}


def fetch_snapshot_rows(client, field_names, container=None):
    """One PropertyCollector round-trip over ALL VMs → one row per snapshot.

    field_names is accepted for signature parity with fetch_inventory
    but ignored: rows always carry the full snapshot field set.
    """
    pairs = _collect(client, vim.VirtualMachine, {
        vim.VirtualMachine: {"name", "snapshot.rootSnapshotList",
                             "snapshot.currentSnapshot"}},
        container=container)
    now = datetime.now(timezone.utc)
    rows = []
    for obj, props in pairs:
        tree = props.get("snapshot.rootSnapshotList")
        if not tree:
            continue
        current_id = _ref_id(props.get("snapshot.currentSnapshot"))
        for row in flatten_snapshot_tree(tree):
            del row["snapshot_obj"]
            # created_dt is already tz-aware UTC (see flatten_snapshot_tree)
            created_dt = row.pop("created_dt")
            row["vm_name"] = props.get("name")
            row["vm_id"] = obj._moId
            row["age_days"] = (
                round((now - created_dt).total_seconds() / 86400, 1)
                if created_dt is not None else None)
            row["is_current"] = row["snapshot_id"] == current_id
            rows.append(row)
    return rows


OBJECT_TYPES = {
    "vm": {"vim_type": vim.VirtualMachine, "fields": VM_FIELDS, "label": "VMs",
           "default_fields": ["name", "power_state", "guest_os"]},
    "host": {"vim_type": vim.HostSystem, "fields": HOST_FIELDS, "label": "hosts",
             "default_fields": ["name", "connection_state", "esxi_version"]},
    "datastore": {"vim_type": vim.Datastore, "fields": DATASTORE_FIELDS,
                  "label": "datastores",
                  "default_fields": ["name", "type", "capacity_gb", "free_gb",
                                     "free_pct"]},
    "network": {"vim_type": vim.Network, "fields": NETWORK_FIELDS,
                "label": "networks",
                "default_fields": ["name", "type", "vlan_id"]},
    "cluster": {"vim_type": vim.ClusterComputeResource, "fields": CLUSTER_FIELDS,
                "label": "clusters",
                "default_fields": ["name", "host_count", "drs_enabled",
                                   "ha_enabled"]},
    "snapshot": {"fields": SNAPSHOT_FIELDS, "label": "snapshots",
                 "default_fields": ["name", "vm_name", "age_days", "created"],
                 "fetch": fetch_snapshot_rows},
}


# ── Validation, aggregation, formatting (pure) ───────────────────

def validate_query(object_type, filters, group_by, fields, sort_by=None):
    """Return an error string naming the valid fields, or None if the query is OK."""
    valid = OBJECT_TYPES[object_type]["fields"]
    unknown = [c.field for c in (filters or []) if c.field not in valid]
    if group_by and group_by not in valid:
        unknown.append(group_by)
    if sort_by and sort_by not in valid:
        unknown.append(sort_by)
    unknown.extend(f for f in (fields or []) if f not in valid)
    if unknown:
        return (f"Unknown field(s) {sorted(set(unknown))} for {object_type}. "
                f"Valid fields: {', '.join(sorted(valid))}")
    return None


def aggregate(rows, group_by):
    """Count rows per distinct value of group_by; None becomes '(unknown)'.

    A row whose value is a list (membership field, e.g. networks) counts
    once per element — a multi-homed VM appears under every network it is
    attached to; an empty list counts under '(none)'."""
    counts = {}
    for row in rows:
        value = row.get(group_by)
        if isinstance(value, list):
            keys = [str(element) for element in value] if value else ["(none)"]
        else:
            keys = ["(unknown)" if value is None else str(value)]
        for key in keys:
            counts[key] = counts.get(key, 0) + 1
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))


def format_distribution(pairs, group_by, type_label, limit=0, total=None):
    """total: row count to base percentages on. Defaults to the sum of the
    pair counts — pass the real row count for membership fields, where one
    row can appear in several buckets (percentages may then exceed 100%)."""
    if total is None:
        total = sum(count for _, count in pairs)
    if not pairs or total == 0:
        return f"No matching {type_label}"
    shown = pairs if limit == 0 or len(pairs) <= limit else pairs[:limit]
    lines = [f"Distribution of {group_by} across {total} {type_label}:", ""]
    for value, count in shown:
        lines.append(f"  {value}: {count} ({count / total * 100:.1f}%)")
    if len(shown) < len(pairs):
        rest = pairs[len(shown):]
        lines.append(f"  … and {len(rest)} more values covering "
                     f"{sum(c for _, c in rest)} {type_label} "
                     f"(raise limit for the full distribution)")
    return "\n".join(lines)


def format_rows(rows, field_names, total, type_label, limit):
    matched = len(rows)
    if matched == 0:
        return f"Matched 0 of {total} {type_label}"
    shown = rows if limit == 0 or matched <= limit else rows[:limit]
    header = f"Matched {matched} of {total} {type_label}"
    if len(shown) < matched:
        header += f" (showing {len(shown)} — refine filters or raise limit)"
    lines = [header + ":", ""]

    def display(value):
        if isinstance(value, list):
            return ", ".join(str(v) for v in value) if value else "(none)"
        return value

    for row in shown:
        rest = ", ".join(f"{name}: {display(row.get(name))}"
                         for name in field_names[1:])
        lines.append(f"• {display(row.get(field_names[0]))}"
                     + (f" — {rest}" if rest else ""))
    return "\n".join(lines)


# ── Bulk fetch (one PropertyCollector round-trip per object type) ─

def _collect(client, vim_type, path_specs, container=None):
    """Fetch properties for every object of vim_type under container.

    path_specs: {spec_vim_type: [property paths]} — one PropertySpec per
    entry, so subtype-only properties (e.g. DVPortgroup config) can ride
    along with the base type's paths.
    Returns a list of (managed_object, {path: value}) tuples. Properties
    vCenter does not return (unset / not applicable) are simply absent.
    """
    view = client.get_container_view(vim_type, container=container)
    try:
        collector = client.content.propertyCollector
        # pyVmomi's VMODL types take keyword args at runtime, but its type
        # stubs declare no constructor parameters — hence the pyright ignores.
        traversal_spec = vmodl.query.PropertyCollector.TraversalSpec(
            name="traverse", type=vim.view.ContainerView, path="view", skip=False)  # pyright: ignore[reportCallIssue]
        obj_spec = vmodl.query.PropertyCollector.ObjectSpec(
            obj=view, skip=True, selectSet=[traversal_spec])  # pyright: ignore[reportCallIssue]
        prop_specs = [
            vmodl.query.PropertyCollector.PropertySpec(
                type=spec_type, pathSet=sorted(paths), all=False)  # pyright: ignore[reportCallIssue]
            for spec_type, paths in path_specs.items()
        ]
        filter_spec = vmodl.query.PropertyCollector.FilterSpec(
            objectSet=[obj_spec], propSet=prop_specs)  # pyright: ignore[reportCallIssue]
        options = vmodl.query.PropertyCollector.RetrieveOptions()

        results = []
        response = collector.RetrievePropertiesEx([filter_spec], options)
        while response:
            for obj_content in response.objects:
                props = {p.name: p.val for p in obj_content.propSet}
                results.append((obj_content.obj, props))
            if not response.token:
                break
            response = collector.ContinueRetrievePropertiesEx(response.token)
        return results
    finally:
        view.Destroy()


def fetch_inventory(client, object_type, field_names, container=None):
    """Fetch field_names for all objects of object_type; returns list of dicts."""
    cfg = OBJECT_TYPES[object_type]
    fetch = cfg.get("fetch")
    if fetch is not None:
        return fetch(client, field_names, container=container)
    base_type = cfg["vim_type"]
    field_map = cfg["fields"]

    path_specs = {}
    for field_name in field_names:
        spec = field_map[field_name]
        spec_type = spec.get("spec_type", base_type)
        path_specs.setdefault(spec_type, set()).update(spec["paths"])
    # The base PropertySpec must not be empty; "name" is always safe.
    path_specs.setdefault(base_type, set()).add("name")

    raw = _collect(client, base_type, path_specs, container=container)

    # Resolve managed-object references (host/cluster) to names with bulk
    # lookups keyed by moId — never per-object calls.
    ctx = {}
    if object_type == "vm" and ("host" in field_names or "cluster" in field_names):
        host_paths = {vim.HostSystem: {"name", "parent"}}
        ctx["host_info"] = {
            obj._moId: props
            for obj, props in _collect(client, vim.HostSystem, host_paths)
        }
    if "cluster" in field_names and object_type in ("vm", "host"):
        ctx["cr_names"] = {
            obj._moId: props.get("name")
            for obj, props in _collect(
                client, vim.ComputeResource, {vim.ComputeResource: {"name"}})
        }
    resolve_types = {field_map[f].get("resolve") for f in field_names}
    resolve_types.discard(None)
    if resolve_types:
        ctx["ref_names"] = {
            obj._moId: props.get("name")
            for ref_type in sorted(resolve_types, key=lambda t: t.__name__)
            for obj, props in _collect(client, ref_type, {ref_type: {"name"}})
        }

    rows = []
    for obj, props in raw:
        props["_moId"] = obj._moId
        props["_type"] = type(obj).__name__
        row = {}
        for field_name in field_names:
            try:
                row[field_name] = field_map[field_name]["extract"](props, ctx)
            except Exception:
                row[field_name] = None
        rows.append(row)
    return rows


def find_object(client, object_type, ident, id_prefix):
    """Resolve a moId (ident starting with id_prefix) or a display name to
    the managed object, via one bulk name fetch — never per-object calls.

    Names match case-insensitively and must be unique. Returns
    (managed_object, None) on success, else (None, error_message).
    """
    cfg = OBJECT_TYPES[object_type]
    pairs = _collect(client, cfg["vim_type"], {cfg["vim_type"]: {"name"}})
    if ident.startswith(id_prefix):
        for obj, _ in pairs:
            if obj._moId == ident:
                return obj, None
        return None, f"'{ident}' not found (no {cfg['label']} with that ID)"
    matches = [(obj, props) for obj, props in pairs
               if (props.get("name") or "").lower() == ident.lower()]
    if len(matches) == 1:
        return matches[0][0], None
    if not matches:
        return None, f"'{ident}' not found among {len(pairs)} {cfg['label']}"
    ids = ", ".join(obj._moId for obj, _ in matches)
    return None, (f"Name '{ident}' is ambiguous ({len(matches)} matches: "
                  f"{ids}). Use the ID instead.")


def run_inventory_query(client, object_type, filters=None, group_by=None,
                        fields=None, limit=50, container=None,
                        sort_by=None, descending=True):
    """Validate → bulk-fetch → filter → sort → aggregate or list. Returns display text."""
    error = validate_query(object_type, filters, group_by, fields, sort_by)
    if error:
        return error
    cfg = OBJECT_TYPES[object_type]
    display_fields = fields or cfg["default_fields"]
    filter_fields = {c.field for c in (filters or [])}
    if group_by and fields is None:
        needed = {group_by} | filter_fields
    else:
        needed = set(display_fields) | filter_fields
        if group_by:
            needed.add(group_by)
        if sort_by:
            needed.add(sort_by)
    rows = fetch_inventory(client, object_type, sorted(needed),
                           container=container)
    total = len(rows)
    matched = apply_filters(rows, filters or [])
    if group_by:
        return format_distribution(aggregate(matched, group_by), group_by,
                                   cfg["label"], limit, total=len(matched))
    if sort_by:
        matched = sort_rows(matched, sort_by, descending)
    return format_rows(matched, display_fields, total, cfg["label"], limit)


# ── VMware Tools / Changed Block Tracking check ──────────────────

_TOOLS_CBT_FIELDS = ["name", "vm_id", "power_state", "tools_installed",
                     "tools_running_status", "cbt_status", "cbt_enabled",
                     "cbt_disabled_disks"]


def tools_cbt_report(client, only_issues=False, limit=50):
    """Tools/CBT counts across all VMs, then one row per VM."""
    rows = fetch_inventory(client, "vm", _TOOLS_CBT_FIELDS)
    total = len(rows)
    lines = []
    for field in ("tools_installed", "cbt_status"):
        lines += [format_distribution(aggregate(rows, field), field, "VMs"), ""]
    if only_issues:
        # Unreadable values stay in: they are not a confirmed pass.
        rows = [row for row in rows if row["tools_installed"] is not True
                or row["cbt_status"] != "enabled"]
    rows = sort_rows(rows, "name", descending=False)
    lines.append(format_rows(rows, _TOOLS_CBT_FIELDS, total, "VMs", limit))
    return "\n".join(lines)


def tools_cbt_detail(vm):
    """Tools state and every ctkEnabled flag of one VM."""
    config, guest = vm.config, vm.guest
    props = {
        "guest.toolsStatus": getattr(guest, "toolsStatus", None),
        "guest.toolsVersionStatus2": getattr(guest, "toolsVersionStatus2", None),
        "config.changeTrackingEnabled": getattr(
            config, "changeTrackingEnabled", None),
        "config.extraConfig": getattr(config, "extraConfig", None),
        "config.hardware.device": getattr(
            getattr(config, "hardware", None), "device", None),
    }

    def show(value):
        return "unknown" if value is None else value

    lines = [
        f"VMware Tools and CBT for VM {vm.name} ({vm._moId}):", "",
        f"Tools installed: {show(_tools_installed(props, {}))}",
        f"Tools running status: {show(getattr(guest, 'toolsRunningStatus', None))}",
        f"Tools version status: {show(props['guest.toolsVersionStatus2'])}",
        f"Tools version: {show(getattr(guest, 'toolsVersion', None))}", "",
        f"CBT status: {show(_cbt_status(props, {}))}",
        f"ctkEnabled = {show(props['config.changeTrackingEnabled'])}",
    ]
    disks = cbt_disks(props)
    if disks is None:
        lines.append("Per-disk ctkEnabled: unknown (VM config not readable)")
    elif not disks:
        lines.append("No virtual disks")
    else:
        lines += [f"{disk['address']}.ctkEnabled = {disk['enabled']}"
                  f"  ({disk['label']})" for disk in disks]
    return "\n".join(lines)
