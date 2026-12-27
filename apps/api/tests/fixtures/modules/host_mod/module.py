from __future__ import annotations

from mate.sdk import Module, ModuleContext, SubModule, route

_versions: dict[str, str] = {"alpha": "1.0"}


class HostModule(Module):
    id = "host_mod"

    async def submodules(self) -> list[SubModule]:
        return [
            SubModule(
                id=name if name == "sample_mod" else f"host_mod_{name}",
                name=name.title(),
                version=version,
                description=f"Part {name}",
                guide=f"# How to use {name.title()}",
                module=Part(name),
            )
            for name, version in _versions.items()
        ]

    @route.post("/parts")
    async def set_parts(self, ctx: ModuleContext, body: dict[str, str]) -> dict[str, bool]:
        _versions.clear()
        _versions.update(body)
        await ctx.refresh_submodules()
        return {"ok": True}

    @route.get("/note")
    async def note(self, ctx: ModuleContext) -> dict[str, str | None]:
        return {"note": await ctx.cache.get("note")}


class Part(Module):
    id = "host_mod_part"

    def __init__(self, name: str) -> None:
        self.name = name

    @route.get("/name")
    async def get_name(self, ctx: ModuleContext) -> dict[str, str]:
        return {"name": self.name, "module_id": ctx.module_id}

    @route.post("/note")
    async def put_note(self, ctx: ModuleContext) -> dict[str, bool]:
        await ctx.cache.set("note", self.name)
        return {"ok": True}
