# Custom modules

A custom module is reusable, idempotent operation code in your project. Use one
when the [built-in modules](modules/index.md) do not provide an operation.
Modules inspect current state, honor `--dry-run`, and return a `CallResult`.

## Create a module

Custom modules live in the top-level `modules/` directory or a directory
supplied by `--modules-path DIR`. A module is a single file or a folder.

A single-file module calls `module()` at the top of the file. This one adds SSH
key generation, which the built-in modules do not cover:

```python
# modules/ssh_key.py
from dataclasses import dataclass
from pathlib import Path

from kitup import CallResult, module
from kitup.context import current_context

module("ssh_key", "Generate an SSH key pair when it is missing.")


@dataclass(slots=True, kw_only=True)
class EnsureResult(CallResult):
    """Result of ``ssh_key.ensure``."""

    path: str = ""


def ensure(path: str, *, comment: str = "") -> EnsureResult:
    """Generate an ed25519 SSH key pair at ``path`` when it does not exist."""
    ctx = current_context()
    key = Path(path).expanduser()
    if key.exists():
        return ctx.changed(EnsureResult(changed=False, summary=f"ensure ssh key {key}", path=str(key)))
    if ctx.dry_run:
        return ctx.changed(EnsureResult(changed=True, summary=f"would generate ssh key {key}", path=str(key)))
    key.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    ctx.run("ssh-keygen", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(key))
    return ctx.changed(EnsureResult(changed=True, summary=f"generated ssh key {key}", path=str(key)))
```

The example checks current state, honors `--dry-run`, and records the result.
Use `current_context()` or the `ctx` proxy (`from kitup import ctx`).

A package module calls `module()` in its `__init__.py`; every file in the folder
belongs to that module:

```text
modules/firewall/
├── __init__.py
├── port.py
└── _helpers.py
```

```python
# modules/firewall/__init__.py
from kitup import module

module("firewall", "Firewalld ports and services.")
```

```python
# modules/firewall/port.py
from dataclasses import dataclass

from kitup import CallResult
from kitup.context import current_context
from kitup.errors import TaskFailed

_PROTOCOLS = ("tcp", "udp")
_STATES = ("present", "absent")


@dataclass(slots=True, kw_only=True)
class PortResult(CallResult):
    """Result of ``firewall.port``."""

    port: str = ""


def port(number: int, *, protocol: str = "tcp", state: str = "present") -> PortResult:
    """Ensure a firewalld port is open or closed."""
    ctx = current_context()
    if protocol not in _PROTOCOLS:
        raise TaskFailed(f"unsupported protocol: {protocol}")
    if state not in _STATES:
        raise TaskFailed(f"unsupported state: {state}")
    if not 1 <= number <= 65535:
        raise TaskFailed(f"invalid port: {number}")

    spec = f"{number}/{protocol}"
    is_open = ctx.probe("firewall-cmd", f"--query-port={spec}", sudo=True).returncode == 0
    if is_open == (state == "present"):
        summary = f"ensure port {spec} is {'open' if is_open else 'closed'}"
        return ctx.changed(PortResult(changed=False, summary=summary, port=spec))
    if ctx.dry_run:
        verb = "open" if state == "present" else "close"
        return ctx.changed(PortResult(changed=True, summary=f"would {verb} port {spec}", port=spec))

    flag = "--add-port" if state == "present" else "--remove-port"
    ctx.run("firewall-cmd", f"{flag}={spec}", sudo=True)
    summary = f"{'opened' if state == 'present' else 'closed'} port {spec}"
    return ctx.changed(PortResult(changed=True, summary=summary, port=spec))
```

`module()` names the module in recorded actions; its optional description appears
in `kitup list-modules`. `_`-prefixed files are private helpers. Use
`kitup list-modules` to check registration.

## Use a module

Bundle tasks import custom modules like any other Python module:

```python
# bundles/base/security.py
from kitup import task, vars
from modules import ssh_key
from modules.firewall.port import port


@task(tags={"security"})
def configure_ssh_and_firewall():
    """Create the deploy key and open the configured web ports."""
    ssh_key.ensure("~/.ssh/deploy", comment="kitup deploy key")
    for number in vars.WEB_PORTS:
        port(number)
```

## Write a module

- Retrieve the context with `current_context()` or the `ctx` proxy.
- Inspect current state and change only what is needed. Honor `ctx.dry_run`
  before every mutation.
- Use `ctx.probe()` for read-only queries and `ctx.run()` for mutations. Pass
  `check=False` to inspect an exit code; commands that cannot start are reported
  with exit code `127`.
- Request privilege with `sudo=True`, never in the command arguments.
- Record and return the result with `ctx.changed(result)`. Set `changed=False`
  when nothing changes.
- Use `ctx.warn()` for non-fatal problems and `ctx.note()` for information.

```python
from dataclasses import dataclass

from kitup import CallResult
from kitup.context import current_context


@dataclass(slots=True, kw_only=True)
class WriteMarkerResult(CallResult):
    """Result of ``write_marker``."""

    path: str = ""


def write_marker(text: str) -> WriteMarkerResult:
    """Write a marker file below the project root."""
    ctx = current_context()
    path = ctx.root / "marker.txt"
    content = text + "\n"
    if path.exists() and path.read_text(encoding="utf-8") == content:
        return ctx.changed(WriteMarkerResult(changed=False, summary=f"ensure file {path}", path=str(path)))
    if ctx.dry_run:
        return ctx.changed(WriteMarkerResult(changed=True, summary=f"would write {path}", path=str(path)))
    path.write_text(content, encoding="utf-8")
    return ctx.changed(WriteMarkerResult(changed=True, summary=f"write {path}", path=str(path)))
```

### Result types

Declare structured results as a `@dataclass(slots=True, kw_only=True)`
`CallResult` subclass with typed fields and defaults. Use the same class on
every return path, with `None` or empty values when a field does not apply.
Use `CallResult` directly when there are no extra fields.

For ad-hoc task code, `UntypedCallResult` stores extra values in `data`.
Read them with `result.data["key"]`:

```python
from kitup import UntypedCallResult

result = ctx.changed(UntypedCallResult(changed=True, summary=f"write {path}", data={"path": str(path)}))
```

kitup names the recorded action after the module and function, such as
`ssh_key.ensure`. Use concise summaries: `write /etc/motd` for a change,
`ensure file /etc/motd` for no change, and `would ...` for a dry run.

Where a command can exit 0 without taking effect — for example
`systemctl enable` on a static unit — verify the mutation by re-running the
probe used for the idempotency check and raising `TaskFailed` on mismatch,
provided the probe reads persisted state. Otherwise trust the exit status,
and never verify during `--dry-run`.

## Reference

The [built-in modules](modules/index.md) use the same API and are good examples
to copy. A missing `module(...)` call is reported by `kitup check` and
`kitup list-modules`.
