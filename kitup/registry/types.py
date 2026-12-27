"""Immutable declaration types for tasks, bundles, and side effects."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..errors import BundleError

if TYPE_CHECKING:
    from .bundle import Bundle

type TaskFunc = Callable[[], Any]


@dataclass(frozen=True, slots=True)
class Condition:
    """A ``when`` predicate with an optional skip message.

    Create one with :func:`condition` or construct it directly. As a ``when``
    condition, the predicate is memoized once per run for each bundle that
    references it. The message is reported when the predicate returns false;
    bare predicates skip silently.
    """

    predicate: Callable[[], bool]
    message: str = ""

    def __post_init__(self) -> None:
        if not callable(self.predicate):
            raise BundleError("condition predicate must be a callable")
        if not isinstance(self.message, str):
            raise BundleError("condition message must be a string")

    def __call__(self) -> bool:
        """Evaluate the wrapped predicate."""
        return self.predicate()


@dataclass(frozen=True, slots=True)
class TaskSpec:
    """Immutable declaration of a task.

    Specs are attached to task functions at decoration time and copied into a
    bundle-owned :class:`Task` when a bundle adopts the declaring module.
    """

    func: TaskFunc
    name: str
    tags: frozenset[str]
    description: str
    declared_in: str | None
    order: int
    when: Condition | Callable[[], bool] | None = None


@dataclass(frozen=True, slots=True)
class Task:
    """A task owned by a bundle."""

    spec: TaskSpec
    bundle: Bundle
    bundle_path: Path | None = None

    @property
    def func(self) -> TaskFunc:
        """The underlying task function."""
        return self.spec.func

    @property
    def name(self) -> str:
        """Human-readable task name."""
        return self.spec.name

    @property
    def tags(self) -> frozenset[str]:
        """Tags used for selection."""
        return self.spec.tags

    @property
    def description(self) -> str:
        """Human-readable description."""
        return self.spec.description

    @property
    def id(self) -> str:
        """Stable identifier, e.g. ``base.install_base_packages``."""
        return f"{self.bundle.id}.{self.func.__name__}"


@dataclass(frozen=True, slots=True)
class SideEffect:
    """A side effect that a task can register."""

    name: str
    func: TaskFunc
    one_shot: bool = True
    description: str = ""
    when: Condition | Callable[[], bool] | None = None


@dataclass(frozen=True, slots=True)
class Module:
    """A task module registered with :func:`module`.

    ``name`` is the action prefix, for example ``"mytool"``. ``module_name`` is
    the dotted Python module that declared it, for example ``"modules.mytool"``.
    ``description`` is the optional human-readable summary shown by
    ``kitup list-modules``.
    """

    name: str
    module_name: str
    description: str = ""
