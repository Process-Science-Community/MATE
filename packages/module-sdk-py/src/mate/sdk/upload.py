"""What a module must look like to run as an upload, read from its manifest alone.

One list for two readers: the platform refuses an upload on ``blockers`` and shows
``notes`` to its reviewer, and ``mate-module validate`` prints both, so an author sees
them before uploading. The Python version of the host is not here: only the platform
knows which interpreter uploads run on.
"""

from __future__ import annotations

from typing import NamedTuple

from mate.sdk.manifest import Manifest


class UploadLimits(NamedTuple):
    blockers: list[str]  # the module cannot be uploaded as it is
    notes: list[str]  # it can, but this part is left out


def upload_limits(manifest: Manifest) -> UploadLimits:
    from packaging.requirements import InvalidRequirement, Requirement

    blockers: list[str] = []
    if manifest.runtime.kind != "python":
        blockers.append(
            f"Only Python modules can be uploaded, this one is {manifest.runtime.kind!r}. "
            "Submit it as a pull request instead."
        )
    if manifest.requirements.event_log.log_model != "case_centric":
        blockers.append(
            "Uploaded modules work on case-centric logs only. Submit an object-centric "
            "module as a pull request."
        )
    for spec in manifest.dependencies.python.packages:
        try:
            requirement = Requirement(spec)
        except InvalidRequirement as exc:
            blockers.append(f"Dependency {spec!r} is not valid: {exc}")
            continue
        if requirement.url:
            blockers.append(
                f"Dependency {spec!r} must come from PyPI. Links and git repositories are "
                "not allowed in an uploaded module."
            )
    notes: list[str] = []
    if manifest.frontend.panel or manifest.frontend.widgets:
        notes.append("Panels and widgets (TSX) are not loaded. The page comes from layout.json.")
    if manifest.ai_models or manifest.model_store:
        notes.append("AI models and model files are not available.")
    if manifest.provides or manifest.requirements.modules:
        notes.append("The module cannot publish events or call other modules.")
    if manifest.consumes:
        notes.append(
            "`@on_event` handlers never run, a precompute neither. Compute in the route when "
            "`ctx.cache.is_current` says that nothing is stored."
        )
    return UploadLimits(blockers, notes)
