"""What the public legal pages say about this instance, and what an admin still has to do.

``GET /legal`` needs no login: the Impressum and the privacy policy must be readable before
signing in. It holds only what the operator configured to be public.
"""

from __future__ import annotations

from typing import cast

from fastapi import APIRouter
from pydantic import BaseModel

from mate.api import secret_box
from mate.api.auth import AdminUserDep
from mate.api.config import Settings, get_settings
from mate.api.db.models import SystemSetting
from mate.api.db.session import SessionDep
from mate.api.modules.feedback import KEEP_DAYS as FEEDBACK_KEEP_DAYS
from mate.api.modules.sandbox import uploads_active
from mate.api.services.retention import LAST_RUN_KEY
from mate.api.storage import is_s3

router = APIRouter(tags=["legal"])

# The fields the law asks for. A phone number is optional: an email and a second way to get
# in touch quickly are enough.
_REQUIRED = (
    "operator_name",
    "operator_address",
    "operator_representative",
    "operator_email",
    "privacy_contact",
)


class Operator(BaseModel):
    name: str
    address: list[str]
    representative: str
    email: str
    phone: str
    privacy_contact: str
    privacy_authority: str


class LegalInfo(BaseModel):
    operator: Operator
    # Settings that are still empty, as environment variable names.
    missing: list[str]
    usage_retention_days: int
    job_retention_days: int
    feedback_retention_days: int
    backup_retention_days: int
    # What this instance does, so the privacy policy only describes what applies.
    tracking_preselected: bool
    object_storage: bool
    datasets: bool
    module_upload: bool


def _missing(settings: Settings) -> list[str]:
    return [name.upper() for name in _REQUIRED if not str(getattr(settings, name)).strip()]


@router.get("/legal", response_model=LegalInfo)
async def legal_info() -> LegalInfo:
    st = get_settings()
    return LegalInfo(
        operator=Operator(
            name=st.operator_name.strip(),
            address=[
                line.strip()
                for line in st.operator_address.replace("\\n", "\n").splitlines()
                if line.strip()
            ],
            representative=st.operator_representative.strip(),
            email=st.operator_email.strip(),
            phone=st.operator_phone.strip(),
            privacy_contact=st.privacy_contact.strip(),
            privacy_authority=st.privacy_authority.strip(),
        ),
        missing=_missing(st),
        usage_retention_days=st.usage_retention_days,
        job_retention_days=st.job_retention_days,
        feedback_retention_days=FEEDBACK_KEEP_DAYS,
        backup_retention_days=st.backup_retention_days,
        tracking_preselected=st.user_tracking_onboarding == "on",
        object_storage=is_s3(),
        datasets=st.hub_datasets_enabled,
        module_upload=uploads_active(),
    )


class PrivacyStatus(BaseModel):
    """What keeps this instance from being ready for real users, for the admin banner."""

    missing_operator_fields: list[str]
    encryption_key_missing: bool
    # When the daily clean-up last ran, and the steps that failed then.
    clean_up_at: str | None
    clean_up_failed: list[str]


@router.get("/admin/privacy-status", response_model=PrivacyStatus)
async def privacy_status(user: AdminUserDep, session: SessionDep) -> PrivacyStatus:
    row = await session.get(SystemSetting, LAST_RUN_KEY)
    run = row.value_json if row and isinstance(row.value_json, dict) else {}
    removed = cast("dict[str, int | None]", run.get("removed") or {})
    return PrivacyStatus(
        missing_operator_fields=_missing(get_settings()),
        encryption_key_missing=not secret_box.can_seal(),
        clean_up_at=run.get("at"),
        clean_up_failed=[step for step, count in removed.items() if count is None],
    )
