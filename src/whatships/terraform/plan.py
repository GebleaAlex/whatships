"""What Terraform itself says it will do: a plan, as ``terraform show -json`` (or ``tofu``) prints it.

The files say what the configuration asks for; a plan says what an apply will do to what exists.
Only a plan knows that changing one attribute replaces a database. When a plan is given, it is
what the report shows for the resources of the directory it was made in.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from ..model import AttributeChange, InfraChange, Infrastructure, Signal
from .diff import is_secret_name, show, stores_data


class PlanError(ValueError):
    """The file is not a plan in JSON; the message says how to make one."""


_HOW = "make it with: terraform plan -out=tfplan && terraform show -json tfplan > plan.json"


@dataclass(slots=True)
class Plan:
    infrastructure: Infrastructure
    # the resources the plan knows, as the files of a directory would name them (``aws_s3_bucket.a``):
    # those of its root module, and those inside the modules it calls
    root: set[str] = field(default_factory=set)
    nested: set[str] = field(default_factory=set)
    gone: set[str] = field(default_factory=set)  # what it destroys, forgets or moves away
    outputs_gone: set[str] = field(default_factory=set)

    @property
    def live(self) -> set[str]:
        """The resources and module calls of its root module that are still there after it."""
        return {address for address in self.root - self.gone if not address.startswith("data.")}


def read(text: str, label: str = "plan") -> Infrastructure:
    return load(text, label).infrastructure


def load(text: str, label: str = "plan") -> Plan:
    try:
        plan = json.loads(text)
    except (ValueError, RecursionError) as error:  # ValueError: also a number too long to read
        why = error.msg if isinstance(error, json.JSONDecodeError) else "nested too deeply, or a number too long"
        raise PlanError(f"{label} is not JSON ({why}); {_HOW}") from error
    if not isinstance(plan, dict):
        raise PlanError(f"{label} is not a Terraform plan; {_HOW}")
    if not any(key in plan for key in ("resource_changes", "planned_values", "configuration", "output_changes")):
        if "values" in plan:
            raise PlanError(
                f"{label} is a Terraform state, not a plan (`terraform show -json` without a plan file prints "
                f"the state); {_HOW}"
            )
        raise PlanError(f"{label} is not a Terraform plan; {_HOW}")
    try:
        return _load(plan, label)
    except (TypeError, AttributeError, KeyError, ValueError) as error:
        raise PlanError(f"{label} does not have the shape of a Terraform plan ({error}); {_HOW}") from error


def _load(plan: dict[str, Any], label: str) -> Plan:
    infrastructure = Infrastructure(source="plan")
    found = Plan(infrastructure)
    for item in _list(plan.get("resource_changes")):
        if not isinstance(item, dict):
            raise TypeError("an entry of resource_changes is not an object")
        _know(found, item.get("address"))
        _know(found, item.get("previous_address"))
        actions = _list(_dict(item.get("change")).get("actions"))
        if actions in (["delete"], ["forget"]):
            found.gone.add(_local(item.get("address")))
        moved_from = item.get("previous_address")
        if isinstance(moved_from, str) and moved_from and moved_from != item.get("address"):
            found.gone.add(_local(moved_from))
        change = _resource(item, label)
        if change is not None:
            infrastructure.changes.append(change)
    configuration = plan.get("configuration")
    if isinstance(configuration, dict):
        _configured(found, configuration.get("root_module"), top=True)
    for name, item in sorted(_dict(plan.get("output_changes")).items()):
        actions = _list(_dict(item).get("actions"))
        if actions in (["no-op"], []):
            continue
        action = "add" if actions == ["create"] else "remove" if actions == ["delete"] else "change"
        signals = []
        if action == "remove":
            found.outputs_gone.add(f"output.{name}")
            signals.append(Signal("check", "output-removed", f"Anything that reads `output.{name}` stops working."))
        infrastructure.changes.append(InfraChange(f"output.{name}", "output", action, label, signals=signals))  # type: ignore[arg-type]
    drifted = [
        str(_dict(d).get("address", "?"))
        for d in _list(plan.get("resource_drift"))
        if _dict(_dict(d).get("change")).get("actions") not in (["no-op"], None)
    ]
    if drifted:
        some = ", ".join(f"`{a}`" for a in drifted[:5]) + (f" and {len(drifted) - 5} more" if len(drifted) > 5 else "")
        message = (
            f"Terraform found {len(drifted)} resource{'s' if len(drifted) != 1 else ''} changed outside it since "
            f"the last apply ({some}). Where the configuration says otherwise, this apply puts them back."
        )
        infrastructure.notes.append(Signal("check", "drift", message))
    if plan.get("errored"):
        message = "Terraform stopped with an error while planning: this plan is incomplete."
        infrastructure.notes.append(Signal("attention", "plan-errored", message))
    order = {"remove": 0, "replace": 0, "change": 1, "move": 2, "forget": 2, "add": 3, "import": 3, "read": 4}
    infrastructure.changes.sort(key=lambda c: (c.kind != "resource", order.get(c.action, 9), c.address))
    return found


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


_INSTANCE = re.compile(r"\[[^\]]*\]")


def _local(address: Any) -> str:
    """A resource address as the files of its own directory write it: no module path, no instance key."""
    parts = _INSTANCE.sub("", address).split(".") if isinstance(address, str) else []
    while len(parts) > 2 and parts[0] == "module":
        parts = parts[2:]
    return ".".join(parts)


def _know(plan: Plan, address: Any) -> None:
    """Note a resource address of the plan under the name the files of its directory give it."""
    if not isinstance(address, str) or not address:
        return
    parts = _INSTANCE.sub("", address).split(".")
    if len(parts) > 2 and parts[0] == "module":
        plan.root.add(f"module.{parts[1]}")  # the call is in the root module; what it makes is inside
        plan.nested.add(_local(address))
    else:
        plan.root.add(".".join(parts))


def _configured(plan: Plan, module: Any, *, top: bool, depth: int = 0) -> None:
    """Every resource the plan's configuration declares, unchanged ones included."""
    if not isinstance(module, dict) or depth > 20:
        return
    for resource in _list(module.get("resources")):
        address = _dict(resource).get("address")
        if isinstance(address, str) and address:
            (plan.root if top else plan.nested).add(address)
    for name, call in _dict(module.get("module_calls")).items():
        if top:
            plan.root.add(f"module.{name}")
        _configured(plan, _dict(call).get("module"), top=False, depth=depth + 1)


def _resource(item: dict[str, Any], label: str) -> InfraChange | None:
    change = _dict(item.get("change"))
    actions = _list(change.get("actions"))
    address = str(item.get("address") or "?")
    kind = "data" if item.get("mode") == "data" else "resource"
    module = str(item.get("module_address") or label)
    type_ = str(item.get("type") or "")
    stateful = kind == "resource" and stores_data(type_)
    previous = item.get("previous_address") if isinstance(item.get("previous_address"), str) else None
    signals: list[Signal] = []

    if actions == ["no-op"] or not actions:
        if previous and previous != address:
            signals.append(Signal("info", "moved", f"Was `{previous}`: the existing resource is kept."))
            return InfraChange(address, kind, "move", module, signals=signals, moved_from=previous)
        return None
    if actions == ["read"]:
        return None  # a data source read during apply: nothing changes
    if actions == ["forget"]:
        signals.append(Signal("info", "forgotten", "Leaves the state; the real resource is not destroyed."))
        return InfraChange(address, kind, "forget", module, signals=signals)
    attributes = _attributes(change)
    if "delete" in actions and "create" in actions:
        because = [_path(p) for p in _list(change.get("replace_paths"))]
        why = f" because {', '.join(f'`{p}`' for p in because[:3])} changed" if because else ""
        reason = _REASONS.get(str(item.get("action_reason") or ""), "")
        order = (
            "created first, then the old one destroyed" if actions[0] == "create" else "destroyed, then created again"
        )
        if stateful:
            message = f"`{address}` is replaced{why}{reason}: {order}. It holds data, and the new one starts empty."
            signals.append(Signal("attention", "replaces-data", message))
        else:
            signals.append(Signal("check", "replaces-resource", f"`{address}` is replaced{why}{reason}: {order}."))
        return InfraChange(address, kind, "replace", module, attributes=attributes, signals=signals)
    if actions == ["delete"]:
        reason = _REASONS.get(str(item.get("action_reason") or ""), "")
        if stateful:
            message = f"`{address}` is destroyed{reason}. It holds data."
            signals.append(Signal("attention", "destroys-data", message))
        else:
            signals.append(Signal("check", "destroys-resource", f"`{address}` is destroyed{reason}."))
        return InfraChange(address, kind, "remove", module, signals=signals)
    if actions == ["create"]:
        action = "import" if change.get("importing") else "add"
        return InfraChange(address, kind, action, module, attributes=attributes[:12], signals=signals)  # type: ignore[arg-type]
    if change.get("importing"):
        signals.append(Signal("info", "imported", "Adopted from what already exists, then changed."))
    if previous and previous != address:
        signals.append(Signal("info", "moved", f"Was `{previous}`."))
    return InfraChange(address, kind, "change", module, attributes=attributes, signals=signals, moved_from=previous)


_REASONS = {
    "replace_because_tainted": " (it is tainted)",
    "replace_because_cannot_update": "",
    "replace_by_request": " (asked for with -replace)",
    "replace_by_triggers": " (a replace_triggered_by fired)",
    "delete_because_no_resource_config": " (it is no longer in the configuration)",
    "delete_because_no_module": " (its module is gone)",
    "delete_because_wrong_repetition": " (count or for_each changed)",
    "delete_because_count_index": " (count went down)",
    "delete_because_each_key": " (its key left for_each)",
    "delete_because_no_move_target": " (a moved block points nowhere)",
}


def _path(parts: Any) -> str:
    if not isinstance(parts, list):
        return str(parts)
    out = ""
    for part in parts:
        out += f"[{part}]" if isinstance(part, int) else (f".{part}" if out else str(part))
    return out


def _attributes(change: dict[str, Any]) -> list[AttributeChange]:
    """The top-level attributes whose value differs, with secrets left out."""
    before, after = _dict(change.get("before")), _dict(change.get("after"))
    unknown = change.get("after_unknown")
    all_unknown = unknown is True
    unknown = _dict(unknown)
    hidden_before = change.get("before_sensitive")
    hidden_after = change.get("after_sensitive")
    found: list[AttributeChange] = []
    for key in [
        *before,
        *(k for k in after if k not in before),
        *(k for k in unknown if k not in before and k not in after),
    ]:
        old, new = before.get(key), after.get(key)
        computed = all_unknown or unknown.get(key) is True
        if old == new and not computed:
            continue
        if old in (None, [], {}, "") and new in (None, [], {}, "") and not computed:
            continue  # nothing became nothing, spelt differently
        secret = _sensitive(hidden_before, key) or _sensitive(hidden_after, key)
        found.append(
            AttributeChange(
                str(key),
                None if not before else "(sensitive)" if secret else _show(str(key), old),
                "(known after apply)" if computed else "(sensitive)" if secret else _show(str(key), new),
            )
        )
    return found


def _sensitive(marks: Any, key: str) -> bool:
    """Whether the plan marks ``key`` as sensitive, in whole or anywhere inside it."""
    if marks is True:
        return True
    mark = marks.get(key) if isinstance(marks, dict) else None
    return _any_true(mark)


def _any_true(value: Any) -> bool:
    if value is True:
        return True
    if isinstance(value, dict):
        return any(_any_true(v) for v in value.values())
    if isinstance(value, list):
        return any(_any_true(v) for v in value)
    return False


def _names_a_secret(value: Any, depth: int = 0) -> bool:
    """Whether a key anywhere inside ``value`` is named like a secret (providers do not mark them all)."""
    if depth > 8:
        return True
    if isinstance(value, dict):
        return any(is_secret_name(str(k)) or _names_a_secret(v, depth + 1) for k, v in value.items())
    if isinstance(value, list):
        return any(_names_a_secret(v, depth + 1) for v in value)
    return False


def _show(key: str, value: Any) -> str | None:
    if value is None:
        return None
    if _names_a_secret(value):
        return "(hidden)"
    return show(key, json.dumps(value, separators=(", ", ": "), ensure_ascii=False))
