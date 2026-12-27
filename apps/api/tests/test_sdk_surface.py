"""The public SDK surface only grows. Removing a name needs the deprecation period in
docs/MODULE_REVIEW.md ("Deprecation rule"): announced in a minor release, removed no earlier
than two minor releases and six months later. If this test fails because you removed a name,
announce it as deprecated instead; if you added one, add it here."""

from __future__ import annotations

import dataclasses

import pytest
from httpx import AsyncClient

import mate.sdk
import mate.sdk.testing
from mate.api.build import build_commit
from mate.sdk.context import ModuleContext
from mate.sdk.manifest import Manifest


def _names(text: str) -> set[str]:
    return set(text.split())


PUBLIC = {
    "mate.sdk": _names(
        """
        Artifact CancellationProtocol Cancelled DependenciesPython EventBusProtocol
        EventLogAccessProtocol EventLogRequirements LayoutItem Manifest ManifestFrontend Module
        ModuleCategory ModuleConfigProtocol ModuleContext ModuleError ModuleLayout
        ModuleManifestError ModuleRegistryProtocol OpenEventLogProtocol OptionalModuleDep
        ProgressReporterProtocol Requirements ResultCacheProtocol RuntimeJvm RuntimePython
        Source SubModule WidgetDrill WidgetEntry WidgetHelp WidgetKpi WidgetView job on_event
        route
        """
    ),
    "mate.sdk.testing": _names(
        """
        EmptyRegistry FakeEventLog MemoryCache MemoryConfig RecordingBus RecordingProgress
        SampleLog build_test_context load_module sample_log
        """
    ),
    "ModuleContext": _names(
        """
        log_id module_id user_id event_log bus registry cache config progress logger workdir
        run_in_process open_event_log object_log cancellation is_admin refresh_submodules
        is_cancelled check_cancelled
        """
    ),
    "manifest keys": _names(
        """
        about ai_models artifacts category config_schema consumes default_enabled dependencies
        description frontend id is_confidential_safe keywords license model_store name outputs
        permissions precompute provides requirements runtime sdk source version
        """
    ),
}


def test_no_public_name_disappears() -> None:
    now = {
        "mate.sdk": set(mate.sdk.__all__),
        "mate.sdk.testing": set(mate.sdk.testing.__all__),
        "ModuleContext": {f.name for f in dataclasses.fields(ModuleContext)}
        | {"is_cancelled", "check_cancelled"},
        "manifest keys": set(Manifest.model_fields),
    }
    removed = {where: sorted(names - now[where]) for where, names in PUBLIC.items()}
    removed = {where: names for where, names in removed.items() if names}
    assert not removed, (
        f"public SDK names removed: {removed}. Deprecate first, see 'Deprecation rule' in "
        "docs/MODULE_REVIEW.md."
    )


@pytest.mark.asyncio
async def test_diagnostics_names_the_sdk_version_and_the_build(client: AsyncClient) -> None:
    """A rejected upload says which SDK the platform has; so does the support blob."""
    body = (await client.get("/api/v1/system/diagnostics")).json()
    assert body["versions"]["mate_sdk"] == mate.sdk.__version__
    assert body["commit"] == build_commit()
    # Everyone may ask /health, and an exact build helps an attacker more than a visitor.
    assert "commit" not in (await client.get("/health")).json()
