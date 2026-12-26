"""`Module` base class - the only thing a module's `module.py` must subclass."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar

from mate.sdk.errors import ModuleError


@dataclass(frozen=True)
class SubModule:
    """A module another module brings along at runtime (see `Module.submodules`).

    It gets its own tile, page, settings and job names. Everything not listed
    here - requirements, settings schema, panel, permissions - comes from the
    parent's manifest, and both share one result cache per log.
    """

    # "<parent id>_<name>", so a module can only ever add ids of its own.
    id: str
    name: str
    version: str
    description: str
    # The instance whose `@route` / `@job` / `@on_event` handlers are bound. Not
    # compared: an otherwise equal entry keeps its loaded instance on a refresh.
    module: Module = field(compare=False)
    about: str | None = None
    keywords: tuple[str, ...] = ()
    # Its how-to-use guide in the `HOW_TO_USE.md` format.
    guide: str | None = None


class Module:
    """Base class for module implementations.

    A subclass must declare ``id`` matching the manifest ``id``. Methods
    decorated with `@route.*`, `@on_event`, or `@job` are bound by the
    platform loader at startup - there is no manual registration.

    Authors should not instantiate Module subclasses themselves; the loader
    does that exactly once per module.
    """

    id: ClassVar[str] = ""

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        if not cls.id:
            raise ModuleError(
                f"{cls.__name__} must declare an `id` class attribute matching its manifest id."
            )
        if not cls.id.replace("_", "").isalnum() or not cls.id.islower():
            raise ModuleError(
                f"Module id {cls.id!r} on {cls.__name__} must be lowercase snake_case."
            )

    async def submodules(self) -> list[SubModule]:
        """Modules this one brings along, e.g. one per plugin it can run.

        Read after the module loads and on `ctx.refresh_submodules()`. Only for
        reviewed `in_process` modules; it runs during boot, so keep it fast.
        """
        return []
