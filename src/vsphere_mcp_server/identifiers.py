"""Validation of caller-supplied identifiers."""

import re


def url_part(value: str) -> str:
    """Check a caller-supplied vSphere ID before it goes into a REST URL.

    Without this, an ID such as "vm-1/power/stop?x=" would reach a different
    endpoint than the tool's own, bypassing DISABLED_TOOLS. Refusing is safer
    than percent-encoding, which a proxy or vCenter may decode again.
    """
    if not re.fullmatch(r"[A-Za-z0-9_.:-]+", value) or value in (".", ".."):
        raise ValueError(f"invalid vSphere identifier {value!r}")
    return value
