"""What changed in a Terraform configuration between two commits, read from the files alone.

No state, no credentials, no ``terraform`` binary: this says what the *configuration* asks for
now that it did not before. What an apply will actually do is for a plan to say (see
``plan.py``); the files can still tell a great deal, and they are always there.
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from posixpath import basename, dirname

from ..config import Config, matches_any
from ..gitrepo import FileChange, Repo
from ..model import AttributeChange, InfraChange, Infrastructure, Level, Signal
from . import hcl

# Resources that hold data: losing one is not undone by applying again.
STATEFUL = re.compile(
    r"^(aws_(db_|rds_|dynamodb_table|s3_bucket$|ebs_volume|efs_file_system|elasticache_|redshift_|docdb_|neptune_"
    r"|opensearch_domain|elasticsearch_domain|kinesis_stream|sqs_queue|msk_cluster|backup_vault|kms_key$|secretsmanager_secret$"
    r"|ecr_repository$|cognito_user_pool$|memorydb_|timestream|fsx_|glacier_vault|lightsail_database)"
    r"|google_(sql_database|storage_bucket$|bigquery_(dataset|table)|spanner_|bigtable_|compute_disk|filestore_|redis_instance"
    r"|firestore_database|kms_crypto_key$|pubsub_topic$|secret_manager_secret$|artifact_registry_repository)"
    r"|azurerm_(storage_account$|storage_container|sql_|mssql_|postgresql_|mysql_|mariadb_|cosmosdb_|managed_disk|redis_cache"
    r"|key_vault$|key_vault_key|servicebus_|eventhub|container_registry$)"
    r"|digitalocean_(database_|volume$|spaces_bucket)|kubernetes_persistent_volume|helm_release$|mongodbatlas_cluster"
    r"|postgresql_database|mysql_database|snowflake_(database|schema|table)|cloudflare_r2_bucket|vault_mount)"
)
# Of those, the ones where a changed attribute may mean a replacement that loses what is stored.
# A queue or a topic is changed in place; a database or a disk is not always.
_REPLACED_WITH_LOSS = re.compile(
    r"db_|rds_|sql|database|dynamodb_table|ebs_volume|disk|efs_file_system|filestore|elasticache|redis|memorydb"
    r"|opensearch|elasticsearch|redshift|docdb|neptune|cosmosdb|spanner|bigtable|bigquery_table|persistent_volume"
    r"|mongodbatlas|snowflake|fsx_|timestream|msk_cluster"
)
# Named like something that holds data, but only sits beside it: a group, a rule, a setting.
_STORES_NOTHING = re.compile(
    r"parameter_group|subnet_group|option_group|security_group|firewall_rule|network_rule|_rule$|_policy$"
    r"|_configuration$|event_subscription|_proxy|role_association|_association$|_attachment$|authorization_rule"
    r"|_endpoint|private_link|diagnostic|_alias$|_grant$|_user$|_role$|_acl$|_tag$|_notification$|_lock$"
)
_SECRET = re.compile(
    r"(?<![a-z])pass(?![a-z])|passw(or)?d|passphrase|secret|token|credential|certificate_body|connection_?str"
    r"|conn_?str|private_?key|sensitive|api_?key|access_?key|signing_?key"
    r"|(?<!hash)(?<!range)(?<!sort)(?<!partition)(?<!primary)(?<!foreign)(?<!kms)_key$"
    r"|(?<![a-z])sas(?![a-z])|database_url|db_url|(?<![a-z])dsn(?![a-z])|webhook|auth_?token|authorization"
    r"|basic_auth|auth_string|cookie|signature",
    re.IGNORECASE,
)
# A value that carries a credential whatever the attribute is called.
_SECRET_VALUE = re.compile(
    r"://[^/\s:@\"]+:[^/\s@\"]+@|-----BEGIN|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{20,}|\bxox[baprs]-"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.|\bsk-[A-Za-z0-9_-]{20,}|\bAccountKey=|\bSharedAccessKey=|(?i:\bpassword=)"
)
# A name that ends in the secret itself (`password`, `api_key`), not in something about it (`password_length`).
_ENDS_LIKE_A_SECRET = re.compile(r"(?i)(pass(word|wd|phrase)?|secret|token|credentials?|key|pin)$")
# A key written inside a value: "password": ..., password = ..., password: ...
_KEY_INSIDE = re.compile(
    r"""["']([\w.-]+)["']\s*(?:=(?![=>~])|:)"""
    r"""|(?<![\w"'.-])([A-Za-z_][\w-]*)\s*=(?![=>~])"""
    r"""|(?<![\w"'.-])([A-Za-z_][\w-]*):\s"""
)
# Resources that are a secret: what they hold is hidden under any attribute that carries it.
_SECRET_TYPE = re.compile(r"secret|password|credential|api_key|access_key|private_key|_token$|htpasswd")
_SECRET_ATTRIBUTE = re.compile(
    r"(value|value_wo|data|data_wo|string_data|binary_data|plaintext_value|encrypted_value|data_json|secret_\w+"
    r"|content|payload|plaintext|result)(\.|\[|$)"
)
# A reference or a constant says nothing secret, whatever it is assigned to.
_PLAIN = re.compile(
    r"(var|local|data|module|each|count|self|path|terraform|[a-z][a-z0-9]*_\w+)\.[\w.\[\]\"*-]+|true|false|null|\d+|\[\]|\{\}|\"\""
)
# Backend settings that say how the state is reached, not where it is.
_BACKEND_ACCESS = re.compile(
    r"^(encrypt|kms_key_id|dynamodb_table|use_lockfile|acl|profile|role_arn|assume_role.*|skip_\w+|max_retries"
    r"|shared_credentials_files?|shared_config_files?|use_oidc|use_azuread_auth|use_msi|sse_\w+|lock_table"
    r"|retry_\w+|insecure|use_path_style|force_path_style)$"
)
_VALUE_LIMIT = 80


def stores_data(type_: str) -> bool:
    """Whether losing a resource of this type loses data with it."""
    return bool(STATEFUL.match(type_)) and not _STORES_NOTHING.search(type_)


def is_secret_name(name: str) -> bool:
    return _SECRET.search(name) is not None


@dataclass(slots=True)
class Entity:
    """Something a configuration declares: a resource, a variable, a provider requirement."""

    address: str
    kind: str
    type: str  # the resource type, for resources and data sources
    file: str
    values: dict[str, str] = field(default_factory=dict)  # "lifecycle.prevent_destroy" -> "true"


def collect(
    repo: Repo,
    old: str,
    new: str,
    files: list[FileChange],
    config: Config,
    pull_requests_touching: Callable[[str], list[int]] | None = None,
    only: set[str] | None = None,
) -> Infrastructure:
    """Every infrastructure change among ``files``, the changes between the trees ``old`` and ``new``.

    ``only``, when given, is the set of paths that count: a file outside it is the same on
    production already, whatever the two trees say, and is left out of both sides.
    """
    infrastructure = Infrastructure()
    directories: dict[str, list[FileChange]] = defaultdict(list)
    for change in files:
        for path in filter(None, (change.path, change.old_path)):
            name = basename(path)
            if not _wanted(path, config):
                continue
            if name.endswith(_READ) or name == ".terraform.lock.hcl":
                directories[dirname(path)].append(change)
            elif name.endswith((".tfvars.json", ".tf.json", ".tofu.json")) and path == change.path:
                infrastructure.other_files.append(path)  # named, not read: JSON configuration is rare
    for directory in sorted(directories):
        then = _read(repo, old, directory, only)
        now = _read(repo, new, directory, only)
        found = compare(then, now, directory or ".")
        for item in found:
            if item.file and pull_requests_touching is not None:
                item.pull_requests = pull_requests_touching(item.file)
        infrastructure.changes += found
    return infrastructure


def _wanted(path: str, config: Config) -> bool:
    if matches_any(path, config.terraform_ignore) or matches_any(path, config.ignore):
        return False
    if "/.terraform/" in f"/{path}":
        return False  # downloaded modules and providers, when someone committed them
    if not config.terraform_paths:
        return True
    return any(
        path == p.rstrip("/") or path.startswith(p.rstrip("/") + "/") or matches_any(path, [p])
        for p in config.terraform_paths
    )


_READ = (".tf", ".tofu", ".tfvars")  # OpenTofu reads main.tofu, and prefers it to main.tf


def _read(repo: Repo, ref: str, directory: str, only: set[str] | None = None) -> dict[str, str]:
    """The Terraform files of one directory (a module is a directory, not a tree) at ``ref``."""
    names = (*_READ, ".terraform.lock.hcl")
    paths = [p for p in repo.list_files(ref, [directory or "."]) if dirname(p) == directory and p.endswith(names)]
    return repo.read_many(ref, [p for p in paths if only is None or p in only])


def declared(repo: Repo, ref: str, directory: str) -> set[str]:
    """The resources and module calls the files of ``directory`` declare at ``ref``, by address."""
    entities, _ = _entities(_read(repo, ref, "" if directory == "." else directory))
    return {address for address, entity in entities.items() if entity.kind in ("resource", "module")}


def _unindexed(address: str) -> str:
    """``aws_x.a[0]`` and ``aws_x.a["k"]`` are instances of ``aws_x.a``, which is what the files declare."""
    return re.sub(r"\[[^\]]*\]$", "", address.strip())


def _parsed(content: str) -> tuple[hcl.Block | None, str]:
    """The file as blocks, or ``None`` and why it could not be read."""
    try:
        return hcl.parse(content), ""
    except hcl.HclError as error:
        return None, str(error)


def _unreadable(files: dict[str, str]) -> set[str]:
    return {path for path, content in files.items() if _parsed(content)[0] is None}


def compare(then: dict[str, str], now: dict[str, str], module: str) -> list[InfraChange]:
    """The changes between two versions of one module, given as ``{path: text}``."""
    # a file that cannot be read on one side is not compared on the other either: what it held
    # would otherwise all look destroyed, or all look new
    opaque = _unreadable(then) | _unreadable(now)
    before, notes_before = _entities(then, opaque)
    after, notes_after = _entities(now, opaque)
    changes: list[InfraChange] = []

    moves = {_unindexed(source): _unindexed(target) for source, target in notes_after.get("moved", []) if source}
    imported = {address for address, _ in notes_after.get("import", [])}
    removed = {address: e for address, e in before.items() if address not in after}
    added = {address: e for address, e in after.items() if address not in before}

    def destination(source: str) -> str | None:
        """Where a chain of moved blocks leaves ``source``."""
        seen = {source}
        target = moves.get(source)
        while target is not None and target in moves and moves[target] not in seen:
            seen.add(target)
            target = moves[target]
        return target if target != source else None

    # a moved block pairs an address that disappeared with one that appeared: nothing is destroyed
    for source in list(removed):
        target = destination(source)
        if target is None:
            continue
        if target in added:
            entity, gone = added.pop(target), removed.pop(source)
            attributes = _attribute_changes(gone.values, entity.values, entity.kind, target, entity.type)
            signals: list[Signal] = [
                Signal("info", "moved", f"Was `{source}`: a moved block keeps the existing resource.")
            ]
            if attributes:
                signals += _change_signals(entity, gone, attributes)
            changes.append(
                InfraChange(target, entity.kind, "move", module, entity.file, attributes, signals, moved_from=source)
            )
        elif target.startswith("module.") and ".".join(target.split(".")[:2]) in after:
            gone = removed.pop(source)
            inside = ".".join(target.split(".")[:2])
            message = f"Was `{source}`: a moved block hands the existing resource to `{inside}`. What that module declares for it is not compared here."
            changes.append(
                InfraChange(
                    target,
                    gone.kind,
                    "move",
                    module,
                    gone.file,
                    [],
                    [Signal("info", "moved", message)],
                    moved_from=source,
                )
            )
    for source, target in moves.items():  # out of a module, whose inside the files of this directory do not show
        if source.startswith("module.") and target in added and source not in before:
            entity = added.pop(target)
            message = f"Was `{source}`: a moved block keeps the existing resource."
            changes.append(
                InfraChange(
                    target,
                    entity.kind,
                    "move",
                    module,
                    entity.file,
                    [],
                    [Signal("info", "moved", message)],
                    moved_from=source,
                )
            )

    # the same type, gone under one name and back under another with the same content: a rename
    # nobody told Terraform about, which it carries out by destroying and creating
    renamed: dict[str, str] = {}
    for address, entity in list(added.items()):
        if entity.kind != "resource":
            continue
        twin = next(
            (
                a
                for a, e in removed.items()
                if e.kind == "resource"
                and e.type == entity.type
                and e.values == entity.values
                and a not in renamed.values()
            ),
            None,
        )
        if twin is not None:
            renamed[address] = twin

    for address, entity in added.items():
        signals = []
        action = "import" if address in imported else "add"
        if entity.kind == "unreadable":
            signals.append(_unread(entity))
        if entity.kind == "variable" and "default" not in entity.values:
            signals.append(
                Signal(
                    "check",
                    "variable-needs-value",
                    f"`{address}` has no default: every environment has to give it a value, or the plan stops to ask.",
                )
            )
        if address in renamed:
            signals.append(
                Signal("info", "renamed-pair", f"Same content as `{renamed[address]}`, which is gone: see that entry.")
            )
        if entity.kind == "resource" and action == "import":
            signals.append(
                Signal("info", "imported", "An import block adopts an existing resource instead of creating one.")
            )
        listed = (
            [] if entity.kind in ("tfvar", "unreadable") else _listing(entity.values, entity.kind, address, entity.type)
        )
        changes.append(InfraChange(address, entity.kind, action, module, entity.file, listed, signals))  # type: ignore[arg-type]

    # removed blocks: "from" -> whether the real resource is destroyed (the default) or only forgotten
    dropping = {_unindexed(address): destroy != "false" for address, destroy in notes_after.get("removed", [])}
    for address, entity in removed.items():
        action, signals = "remove", []
        twin = next((new for new, old in renamed.items() if old == address), None)
        if dropping.get(address) is False:
            action = "forget"
            message = "A removed block with `destroy = false` takes it out of the state and leaves the real resource as it is."
            signals.append(Signal("info", "forgotten", message))
        elif entity.kind == "resource":
            signals.append(_destroy_signal(address, entity.type, twin, by_block=address in dropping))
        elif entity.kind == "module":
            signals.append(
                Signal("check", "destroys-resource", f"The next apply destroys everything `{address}` created.")
            )
        elif entity.kind == "output":
            signals.append(
                Signal(
                    "check",
                    "output-removed",
                    f"Anything that reads `{address}` (another stack through remote state, a pipeline) stops working.",
                )
            )
        elif entity.kind == "backend":
            message = "The backend block is gone, so Terraform would keep its state in a local file: migrate the state (`terraform init -migrate-state`) before anything is applied."
            signals.append(Signal("attention", "backend-change", message))
        elif entity.kind == "unreadable":
            signals.append(_unread(entity))
        changes.append(InfraChange(address, entity.kind, action, module, entity.file, [], signals))  # type: ignore[arg-type]

    # a removed block that is new, for something the files stopped declaring before this promotion
    earlier_blocks = {_unindexed(address) for address, _ in notes_before.get("removed", [])}
    for address, destroy in dropping.items():
        if not address or address in removed or address in earlier_blocks or address in after:
            continue
        kind = "module" if address.startswith("module.") and address.count(".") == 1 else "resource"
        type_ = address.split(".")[-2] if "." in address else ""
        if not destroy:
            message = "A removed block with `destroy = false` takes it out of the state and leaves the real resource as it is."
            changes.append(
                InfraChange(address, kind, "forget", module, None, [], [Signal("info", "forgotten", message)])
            )
        else:
            signal = _destroy_signal(address, type_, None, by_block=True)
            changes.append(InfraChange(address, kind, "remove", module, None, [], [signal]))

    for address, entity in after.items():
        earlier = before.get(address)
        if earlier is None or earlier.values == entity.values:
            continue
        attributes = _attribute_changes(earlier.values, entity.values, entity.kind, address, entity.type)
        changes.append(
            InfraChange(
                address,
                entity.kind,
                "change",
                module,
                entity.file,
                attributes,
                _change_signals(entity, earlier, attributes),
            )
        )

    order = {"remove": 0, "forget": 0, "change": 1, "move": 2, "add": 3, "import": 3}
    kinds = [
        "backend",
        "settings",
        "provider",
        "provider-lock",
        "module",
        "resource",
        "data",
        "variable",
        "tfvar",
        "local",
        "output",
    ]
    rank = {kind: index for index, kind in enumerate(kinds)}
    return sorted(changes, key=lambda c: (rank.get(c.kind, 99), order.get(c.action, 9), c.address))


def _unread(entity: Entity) -> Signal:
    # where the reader stopped, never what it found there: the text may be a value nobody should see
    where = re.match(r"line \d+", entity.values.get("why", ""))
    message = (
        f"`{basename(entity.file)}` could not be read as Terraform"
        + (f" (it stops making sense at {where.group(0)})" if where else "")
        + ". Nothing it declares is in this report, on either side of the change: read its diff."
    )
    return Signal("check", "unread-file", message)


def _destroy_signal(address: str, type_: str, twin: str | None, *, by_block: bool) -> Signal:
    stateful = stores_data(type_)
    if twin is not None:
        message = f"Looks renamed to `{twin}` without a moved block: Terraform destroys this one and creates the other. A `moved` block from `{address}` to `{twin}` keeps it."
        return Signal("attention", "renamed-without-moved", message + (" It holds data." if stateful else ""))
    if by_block:
        start = f"A removed block has the next apply destroy `{address}` (`destroy = true` is what it does when not told otherwise)."
    else:
        start = f"No longer in the configuration: the next apply destroys `{address}`."
    if stateful:
        end = " It holds data: only protection set on the resource itself (deletion protection, a final snapshot) stands in the way."
        return Signal("attention", "destroys-data", start + end)
    return Signal("check", "destroys-resource", start)


_EMPTY = re.compile(r"0|\{\}|\[\]|toset\(\[\]\)|tomap\(\{\}\)|false \? 1 : 0")


def _change_signals(entity: Entity, old: Entity, attributes: list[AttributeChange]) -> list[Signal]:
    signals: list[Signal] = []
    paths = {a.path: a for a in attributes}
    address = entity.address
    if entity.kind == "unreadable":
        return [_unread(entity)]
    if entity.kind == "resource":
        stateful = stores_data(entity.type)
        for meta in ("count", "for_each"):
            if meta not in paths:
                continue
            now = entity.values.get(meta)
            if now is not None and _EMPTY.fullmatch(now):
                held = " It holds data." if stateful else ""
                message = (
                    f"`{meta}` is now `{now}`: every instance of `{address}` is destroyed by the next apply.{held}"
                )
                signals.append(
                    Signal(
                        "attention" if stateful else "check",
                        "destroys-data" if stateful else "destroys-resource",
                        message,
                    )
                )
            else:
                message = f"`{meta}` changes: instances of `{address}` may be created or destroyed, and a resource that gains or loses `{meta}` changes address unless a moved block says where it went."
                signals.append(Signal("check", "instances-change", message))
        guard = paths.get("lifecycle.prevent_destroy")
        if guard is not None and guard.before == "true" and guard.after != "true":
            level: Level = "attention" if stateful else "check"
            signals.append(
                Signal(
                    level,
                    "guard-removed",
                    f"`prevent_destroy` is no longer set on `{address}`: nothing stops a later change from destroying it.",
                )
            )
        if "provider" in paths:
            signals.append(
                Signal(
                    "check",
                    "provider-change",
                    f"`{address}` is handed to another provider configuration. If that one points at another account or region, the resource is created there and the existing one destroyed.",
                )
            )
        if stateful and not signals and _REPLACED_WITH_LOSS.search(entity.type):
            signals.append(
                Signal(
                    "check",
                    "stateful-change",
                    f"`{address}` holds data. Whether this is changed in place or replaced shows only in a plan.",
                )
            )
    elif entity.kind == "module":
        if "source" in paths or "version" in paths:
            signals.append(
                Signal(
                    "check",
                    "module-source",
                    f"`{address}` uses another version of its source: read what changed inside it, the diff here stops at its inputs.",
                )
            )
        for meta in ("count", "for_each"):
            if meta in paths:
                signals.append(
                    Signal(
                        "check",
                        "instances-change",
                        f"`{meta}` changes: instances of `{address}` may be created or destroyed.",
                    )
                )
    elif entity.kind == "backend":
        where = [a.path for a in attributes if not _BACKEND_ACCESS.match(a.path.split(".")[0])]
        if where:
            names = ", ".join(f"`{p}`" for p in where[:4])
            message = f"The backend changes ({names}). If the state lives somewhere else now, migrate it first (`terraform init -migrate-state`): a plan against an empty state proposes to create everything again."
            signals.append(Signal("attention", "backend-change", message))
        else:
            message = "How the state is reached changes, not where it is: `terraform init -reconfigure` is needed before the next plan."
            signals.append(Signal("info", "backend-settings", message))
    elif entity.kind in ("provider", "provider-lock", "settings"):
        versions = [a for a in attributes if "version" in a.path]
        if versions:
            signals.append(
                Signal(
                    "check",
                    "provider-version",
                    f"`{address}`: version {versions[0].before or '(none)'} → {versions[0].after or '(none)'}. A new provider version can plan changes nobody wrote.",
                )
            )
    elif entity.kind == "variable":
        if "default" in paths and paths["default"].after is None:
            signals.append(
                Signal(
                    "check",
                    "variable-needs-value",
                    f"`{address}` lost its default: every environment has to give it a value now.",
                )
            )
        if "type" in paths:
            signals.append(
                Signal(
                    "check",
                    "variable-type",
                    f"The type of `{address}` changes: values set elsewhere (tfvars, pipelines) have to match it.",
                )
            )
    return signals


def _entities(
    files: dict[str, str], opaque: set[str] | frozenset[str] = frozenset()
) -> tuple[dict[str, Entity], dict[str, list[tuple[str, str]]]]:
    """What a module declares, by address; and its ``moved``, ``removed`` and ``import`` blocks.

    The files in ``opaque`` are not read: each is one entity that only knows whether it changed.
    """
    entities: dict[str, Entity] = {}
    notes: dict[str, list[tuple[str, str]]] = defaultdict(list)

    def add(address: str, kind: str, file: str, values: dict[str, str], type_: str = "") -> None:
        if address in entities:  # declared twice (terraform and locals blocks may repeat): merge
            entities[address].values.update(values)
        else:
            entities[address] = Entity(address, kind, type_, file, values)

    for path in sorted(files):
        name = basename(path)
        root, why = _parsed(files[path])
        if root is None or path in opaque:
            add(f"file.{name}", "unreadable", path, {"content": _digest(files[path]), "why": why})
            continue
        if name.endswith(".tfvars"):
            for key in root.attributes:
                # the value itself never leaves this function, only a digest to tell that it differs
                add(f"{name}: {key}", "tfvar", path, {"value": _digest(root.attributes[key])})
            continue
        if name == ".terraform.lock.hcl":
            for block in root.blocks:
                if block.type == "provider" and block.labels:
                    add(
                        f"lock.{block.labels[0].split('/', 1)[-1]}",
                        "provider-lock",
                        path,
                        {"version": block.attributes.get("version", "")},
                    )
            continue
        for block in root.blocks:
            labels = block.labels
            if block.type == "resource" and len(labels) >= 2:
                add(f"{labels[0]}.{labels[1]}", "resource", path, flatten(block), labels[0])
            elif block.type == "data" and len(labels) >= 2:
                add(f"data.{labels[0]}.{labels[1]}", "data", path, flatten(block), labels[0])
            elif block.type == "module" and labels:
                add(f"module.{labels[0]}", "module", path, flatten(block))
            elif block.type == "variable" and labels:
                add(f"var.{labels[0]}", "variable", path, flatten(block))
            elif block.type == "output" and labels:
                add(f"output.{labels[0]}", "output", path, flatten(block))
            elif block.type == "locals":
                for key, value in block.attributes.items():
                    add(f"local.{key}", "local", path, _spread(key, value, top=True))
            elif block.type == "provider" and labels:
                alias = block.attributes.get("alias", "").strip('"')
                add(f"provider.{labels[0]}" + (f".{alias}" if alias else ""), "provider", path, flatten(block))
            elif block.type == "terraform":
                settings = dict(block.attributes)
                for child in block.blocks:
                    if child.type in ("backend", "cloud"):
                        label = f".{child.labels[0]}" if child.labels else ""
                        add("terraform.backend", "backend", path, {"type": child.type + label, **flatten(child)})
                    elif child.type == "required_providers":
                        for provider, value in child.attributes.items():
                            add(
                                f"terraform.required_providers.{provider}",
                                "provider",
                                path,
                                _spread(provider, value, top=True),
                            )
                    else:
                        settings.update({f"{child.type}.{k}": v for k, v in flatten(child).items()})
                if settings:
                    add("terraform", "settings", path, settings)
            elif block.type == "moved":
                notes["moved"].append((block.attributes.get("from", ""), block.attributes.get("to", "")))
            elif block.type == "removed":
                notes["removed"].append(
                    (block.attributes.get("from", ""), flatten(block).get("lifecycle.destroy", "true"))
                )
            elif block.type == "import":
                notes["import"].append((block.attributes.get("to", ""), block.attributes.get("id", "")))
            else:
                add(".".join([block.type, *labels]), block.type, path, flatten(block))
    return entities, notes


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def flatten(block: hcl.Block, prefix: str = "") -> dict[str, str]:
    """A block as ``{path: expression}``: nested blocks and written-out maps become dotted paths."""
    values: dict[str, str] = {}
    for key, value in block.attributes.items():
        values.update(_spread(prefix + key, value))
    seen: dict[str, int] = defaultdict(int)
    for child in block.blocks:
        name = ".".join([child.type, *child.labels])
        seen[name] += 1
        path = prefix + name + (f"[{seen[name] - 1}]" if seen[name] > 1 else "")
        nested = flatten(child, path + ".")
        values.update(nested or {path: "{}"})
    return values


def _spread(path: str, value: str, *, top: bool = False, depth: int = 0) -> dict[str, str]:
    entries = hcl.explode(value) if depth < 3 else None
    if not entries:
        return {("value" if top else path): value}
    spread: dict[str, str] = {}
    for key, inner in entries.items():
        spread.update(_spread(key if top else f"{path}.{key}", inner, depth=depth + 1))
    return spread


def show(path: str, value: str | None, *, secret: bool = False) -> str | None:
    """A value as it may appear in a report: on one line, not too long, and never a secret.

    A value is hidden when any part of its path is named like a secret (``secrets.db``,
    ``set_sensitive.value``), when the caller knows it is one, or when it looks like a credential.
    """
    if value is None:
        return None
    parts = [part for part in re.split(r"[.\[\]]+", path) if part]
    named = secret or any(_SECRET.search(part) for part in parts)
    # `password_length = 16` says nothing secret; `password = 3141592653` is the password
    plain = _PLAIN.fullmatch(value) is not None and not (
        value.isdigit() and parts and _ENDS_LIKE_A_SECRET.search(parts[-1])
    )
    if (named and not plain) or _SECRET_VALUE.search(value):
        return "(hidden)"
    # a key named like a secret anywhere inside: jsonencode({ password = ... }), a list of objects
    if any(_SECRET.search(next(filter(None, key))) for key in _KEY_INSIDE.findall(value)):
        return "(hidden)"
    if value.startswith("<<"):
        return f"(text of {value.count(chr(10))} lines)"
    value = " ".join(value.split())
    return value if len(value) <= _VALUE_LIMIT else value[: _VALUE_LIMIT - 1] + "…"


def _is_secret(kind: str, address: str, type_: str, *versions: dict[str, str]) -> bool:
    """Whether what an entity holds is to be hidden: marked sensitive, named like a secret, or a secret by type."""
    if any(values.get("sensitive") == "true" for values in versions):
        return True
    if kind == "resource":
        secure = any("SecureString" in values.get("type", "") for values in versions)
        return _SECRET_TYPE.search(type_) is not None or (type_ == "aws_ssm_parameter" and secure)
    return kind in ("variable", "local", "output") and is_secret_name(address.split(".", 1)[-1])


def _holds_the_value(kind: str, path: str) -> bool:
    """Whether ``path`` is where an entity keeps its value (not its type, its name or its description)."""
    if kind == "resource":
        return _SECRET_ATTRIBUTE.match(path) is not None
    if kind == "variable":
        return path == "default" or path.startswith("default.")
    if kind == "output":
        return path == "value" or path.startswith("value.")
    return path != "sensitive"


def _attribute_changes(
    before: dict[str, str], after: dict[str, str], kind: str = "", address: str = "", type_: str = ""
) -> list[AttributeChange]:
    if kind in ("tfvar", "unreadable"):
        return [AttributeChange("value", "(not shown)", "(not shown)")]
    secret = _is_secret(kind, address, type_, before, after)
    paths = [*before, *(p for p in after if p not in before)]
    return [
        AttributeChange(
            p,
            show(p, before.get(p), secret=secret and _holds_the_value(kind, p)),
            show(p, after.get(p), secret=secret and _holds_the_value(kind, p)),
        )
        for p in paths
        if before.get(p) != after.get(p)
    ]


def _listing(
    values: dict[str, str], kind: str = "", address: str = "", type_: str = "", most: int = 12
) -> list[AttributeChange]:
    """The attributes of something new, a few of them: enough to recognise what it is."""
    secret = _is_secret(kind, address, type_, values)
    shown = [
        AttributeChange(path, None, show(path, value, secret=secret and _holds_the_value(kind, path)))
        for path, value in list(values.items())[:most]
    ]
    if len(values) > most:
        shown.append(AttributeChange(f"and {len(values) - most} more", None, None))
    return shown
