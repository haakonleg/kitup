"""Architecture rules for built-in modules and embedded worker sources."""

import ast
import importlib
import inspect
import re
import sys
from pathlib import Path
from types import ModuleType

from kitup import PACKAGE_NAME

PACKAGE_DIR = Path(__file__).parents[2] / PACKAGE_NAME
MODULES_DIR = PACKAGE_DIR / "modules"
DOCS_DIR = Path(__file__).parents[2] / "docs" / "modules"
FILE_PRIMITIVES = PACKAGE_DIR / "utils" / "file_primitives.py"
PROTOCOL = PACKAGE_DIR / "privileged" / "protocol.py"
WORKER = PACKAGE_DIR / "privileged" / "worker.py"
CLIENT = PACKAGE_DIR / "privileged" / "client.py"

EMBEDDED_SOURCES = (PROTOCOL, FILE_PRIMITIVES, WORKER)


def _sibling_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                prefix = f"{PACKAGE_NAME}.modules."
                if alias.name.startswith(prefix):
                    imported.add(alias.name.removeprefix(prefix).split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                prefix = f"{PACKAGE_NAME}.modules"
                if node.module == prefix:
                    imported.update(alias.name.split(".")[0] for alias in node.names)
                elif node.module and node.module.startswith(f"{prefix}."):
                    imported.add(node.module.removeprefix(f"{prefix}.").split(".")[0])
            elif node.level == 1:
                if node.module:
                    imported.add(node.module.split(".")[0])
                else:
                    imported.update(alias.name.split(".")[0] for alias in node.names)
            elif node.level == 2:
                if node.module == "modules":
                    imported.update(alias.name.split(".")[0] for alias in node.names)
                elif node.module and node.module.startswith("modules."):
                    imported.add(node.module.removeprefix("modules.").split(".")[0])
                elif node.module:
                    imported.add(node.module.split(".")[0])
            elif node.level == 3:
                if node.module == "modules":
                    imported.update(alias.name.split(".")[0] for alias in node.names)
                elif node.module and node.module.startswith("modules."):
                    imported.add(node.module.removeprefix("modules.").split(".")[0])

    return imported


def _module_names() -> set[str]:
    names = {path.stem for path in MODULES_DIR.glob("*.py") if path.stem != "__init__"}
    names.update(path.name for path in MODULES_DIR.iterdir() if path.is_dir() and (path / "__init__.py").is_file())
    return names


def _module_owner(path: Path) -> str:
    """Return the top-level module that owns a file under ``kitup.modules``."""
    first = path.relative_to(MODULES_DIR).parts[0]
    return Path(first).stem


def test_modules_do_not_import_each_other():
    module_names = _module_names()

    violations = [
        f"{path.relative_to(MODULES_DIR)} imports {imported}"
        for path in sorted(MODULES_DIR.rglob("*.py"))
        for imported in _sibling_imports(path)
        if imported in module_names - {_module_owner(path)}
    ]

    assert not violations, "modules must remain standalone: " + ", ".join(violations)


def _declares_module(path: Path, name: str) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Call):
            continue
        call = node.value
        if not isinstance(call.func, ast.Name) or call.func.id != "module":
            continue
        if not 1 <= len(call.args) <= 2 or not isinstance(call.args[0], ast.Constant):
            continue
        if call.args[0].value != name:
            continue
        if len(call.args) == 2 and not isinstance(call.args[1], ast.Constant):
            continue
        return True
    return False


def test_builtin_modules_register_their_stem():
    """Built-in modules declare their action prefix with ``module(...)``."""
    offenders: list[str] = []
    for path in sorted(MODULES_DIR.glob("*.py")):
        if path.name == "__init__.py":
            continue
        if not _declares_module(path, path.stem):
            offenders.append(str(path.relative_to(MODULES_DIR)))
    for folder in sorted(item for item in MODULES_DIR.iterdir() if item.is_dir() and (item / "__init__.py").is_file()):
        init = folder / "__init__.py"
        if not _declares_module(init, folder.name):
            offenders.append(str(init.relative_to(MODULES_DIR)))

    assert not offenders, "modules must call module(...): " + ", ".join(offenders)


def test_modules_do_not_hard_code_actions():
    """Built-in modules let ``ctx.changed`` infer ``"<module>.<method>"``."""
    offenders = [
        f"{path.relative_to(MODULES_DIR)}:{node.lineno}"
        for path in sorted(MODULES_DIR.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        for keyword in node.keywords
        if keyword.arg == "action" and isinstance(keyword.value, ast.Constant)
    ]

    assert not offenders, "modules must not pass action explicitly: " + ", ".join(offenders)


def test_recording_functions_return_typed_result_dataclasses():
    """Built-in recording methods declare typed dataclass results."""
    offenders: list[str] = []
    untyped: list[str] = []
    for path in sorted(MODULES_DIR.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        result_classes = {
            node.name
            for node in tree.body
            if isinstance(node, ast.ClassDef)
            and any(isinstance(base, ast.Name) and base.id == "CallResult" for base in node.bases)
            and any(
                (isinstance(decorator, ast.Name) and decorator.id == "dataclass")
                or (
                    isinstance(decorator, ast.Call)
                    and isinstance(decorator.func, ast.Name)
                    and decorator.func.id == "dataclass"
                )
                for decorator in node.decorator_list
            )
        }
        untyped.extend(
            f"{path.relative_to(MODULES_DIR)}:{node.lineno}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "UntypedCallResult"
        )
        for function in tree.body:
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)) or function.name.startswith("_"):
                continue
            recording = any(
                isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "changed"
                for node in ast.walk(function)
            )
            if not recording:
                continue
            annotation = ast.unparse(function.returns) if function.returns is not None else ""
            if annotation not in result_classes:
                offenders.append(
                    f"{path.relative_to(MODULES_DIR)}:{function.lineno}:{function.name}->{annotation or 'missing'}"
                )

    assert not offenders, "recording functions must return typed result dataclasses: " + ", ".join(offenders)
    assert not untyped, "built-in modules must declare typed result schemas: " + ", ".join(untyped)


def test_public_module_functions_take_no_context_parameter():
    """Public module functions retrieve the task context themselves."""
    offenders: list[str] = []
    for name in sorted(_module_names()):
        module = importlib.import_module(f"{PACKAGE_NAME}.modules.{name}")
        for function_name in sorted(_public_functions(module)):
            function = getattr(module, function_name)
            if "ctx" in inspect.signature(function).parameters:
                offenders.append(f"{name}.{function_name}")

    assert not offenders, "public module functions must not take ctx: " + ", ".join(offenders)


def test_modules_have_documentation_covering_public_functions():
    """Every built-in module and public function has matching documentation."""
    module_names = _module_names()
    documented = {path.stem for path in DOCS_DIR.glob("*.md") if path.stem != "index"}

    missing = sorted(module_names - documented)
    orphaned = sorted(documented - module_names)

    assert not missing, "modules missing documentation: " + ", ".join(missing)
    assert not orphaned, "documentation without a module: " + ", ".join(orphaned)

    violations: list[str] = []
    for name in sorted(module_names):
        module = importlib.import_module(f"{PACKAGE_NAME}.modules.{name}")
        functions = _public_functions(module)
        documented_functions = _documented_functions(DOCS_DIR / f"{name}.md")
        missing_functions = sorted(functions - documented_functions)
        extra = sorted(documented_functions - functions)
        if missing_functions:
            violations.append(f"{name}: missing {', '.join(missing_functions)}")
        if extra:
            violations.append(f"{name}: sections without a public function {', '.join(extra)}")
    assert not violations, "module docs must match public functions: " + "; ".join(violations)


def _public_functions(module: ModuleType) -> set[str]:
    """Return public function names using the ``list-modules`` convention."""
    exported = getattr(module, "__all__", None)
    if exported is None:
        names = [
            name
            for name, value in vars(module).items()
            if not name.startswith("_") and _declared_in(value, module.__name__)
        ]
    else:
        names = [name for name in exported if isinstance(name, str)]
    return {name for name in names if inspect.isroutine(getattr(module, name, None))}


def _declared_in(value: object, module_name: str) -> bool:
    owner = getattr(value, "__module__", "")
    return owner == module_name or owner.startswith(f"{module_name}.")


def _documented_functions(path: Path) -> set[str]:
    """Return function names from ``## `name(...)` `` headings."""
    documented: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^## `([^`]+)`\s*$", line)
        if match and "(" in match.group(1):
            documented.add(match.group(1).split("(", 1)[0].strip())
    return documented


class _EmbeddedVisitor(ast.NodeVisitor):
    def __init__(self, path: Path) -> None:
        self.path = path
        self.violations: list[str] = []

    def visit_If(self, node: ast.If) -> None:
        # Type-checking-only imports are not executed in the embedded script.
        test = node.test
        if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
            return
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._check(alias.name)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level != 0:
            self.violations.append(f"{self.path.name}: relative import: {node.module or '<unknown>'}")
            return
        if node.module:
            self._check(node.module)

    def _check(self, name: str) -> None:
        top = name.split(".")[0]
        if name == PACKAGE_NAME or name.startswith(f"{PACKAGE_NAME}."):
            self.violations.append(f"{self.path.name}: imports {name}")
        elif top not in sys.stdlib_module_names:
            self.violations.append(f"{self.path.name}: non-stdlib import {name}")


def test_embedded_sources_are_standalone_and_have_no_main_guard():
    """Embedded sources run via ``python -c`` and cannot import the package."""
    violations: list[str] = []
    for path in EMBEDDED_SOURCES:
        visitor = _EmbeddedVisitor(path)
        visitor.visit(ast.parse(path.read_text(encoding="utf-8")))
        violations.extend(visitor.violations)

    assert not violations, "embedded sources must use only the standard library: " + ", ".join(violations)

    offenders = [path.name for path in EMBEDDED_SOURCES if _has_main_guard(path)]
    assert not offenders, "embedded sources must not run on import: " + ", ".join(offenders)


def _has_main_guard(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if not isinstance(test, ast.Compare) or len(test.ops) != 1:
            continue
        if not isinstance(test.ops[0], ast.Eq):
            continue
        left = test.left
        right = test.comparators[0]
        if (
            isinstance(left, ast.Name)
            and left.id == "__name__"
            and isinstance(right, ast.Constant)
            and right.value == "__main__"
        ):
            return True
    return False


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imported.add(node.module.split(".")[0])
    return imported


def test_client_and_worker_do_not_import_json():
    """Only protocol.py may encode or decode the wire format."""
    for path in (CLIENT, WORKER):
        assert "json" not in _imported_modules(path), f"{path.name} must use protocol.py"
