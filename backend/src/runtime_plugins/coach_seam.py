"""The opt-in Coach readiness gate (#1471). Only the reviewed native or Cordis owner can serve."""
from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from src.db.engine import state_gate

from .capability_seams import CapabilitySeam, CapabilityUnavailable, SeamActivation, SeamBlock, register_seam
from .ownership import CompositionBindingError, CompositionDependency, _checked_row, inventory
from .profiles import booted_profile
from .trust import COACH_BUNDLE, COACH_DOMAIN


if TYPE_CHECKING:
    from src.coach.journal import CoachJournalProvider


class CoachSeam(CapabilitySeam):
    def __init__(self, domain: str, *, capability: str) -> None:
        super().__init__(
            domain, capability=capability, route_prefixes=("/api/coach",),
            activate=self._activate_journal, deactivate=self._deactivate_journal,
        )
        self._journal: CoachJournalProvider | None = None
        self._journal_attached = False

    async def _activate_journal(self) -> None:
        from src.scheduler.engine import install_coach_checkins, install_coach_trash_retention

        install_coach_trash_retention(self._purge_trash)
        install_coach_checkins(self._stage_checkins)
        self._journal_attached = True

    async def _deactivate_journal(self) -> None:
        from src.scheduler.engine import remove_coach_jobs

        self._journal_attached = False
        self._journal = None
        remove_coach_jobs()

    async def _purge_trash(self) -> None:
        if self.evaluate() is None:
            await self.journal().purge_expired_trash()

    async def _stage_checkins(self) -> None:
        if self.evaluate() is None:
            await self.journal().stage_held_checkins()

    def journal(self) -> CoachJournalProvider:
        self.require()
        activation = self.activation
        if not self._journal_attached or activation is None:
            raise CapabilityUnavailable(self._blocked("capability_provider_failed"))
        if self._journal is None or self._journal.activation != activation:
            from src.coach.journal import CoachJournalProvider

            self._journal = CoachJournalProvider(activation)
        return self._journal

    def owns_journal(self, provider: CoachJournalProvider) -> bool:
        return self._journal_attached and self._journal is provider and self.activation == provider.activation

    def _blocked(self, reason: str, state: str = "blocked") -> SeamBlock:
        if reason in {"cordis_boot_proof_missing", "cordis_boot_nonce_changed"}:
            reason = reason.replace("cordis_", "coach_", 1)
        elif reason in {"native_boot_proof_missing", "native_boot_nonce_changed"}:
            reason = reason.replace("native_", "coach_", 1)
        return super()._blocked(reason, state)

    def _selected(self) -> bool:
        profile = booted_profile()
        return profile is not None and COACH_BUNDLE in profile.profile.bundles

    async def _decide(self) -> tuple[SeamActivation | None, SeamBlock | None]:
        if not self._selected():
            return None, self._blocked("coach_bundle_not_selected", "off")
        if not self.bundle_selected:
            return None, self._blocked("coach_selection_mismatch")
        if state_gate()[0] != "active":
            return None, self._blocked("coach_state_provider_unavailable")
        activation, block = await super()._decide()
        if activation is not None and activation.owner_kind not in {"cordis", "native"}:
            return None, self._blocked("coach_boot_proof_missing")
        return activation, block

    def evaluate(self) -> SeamBlock | None:
        if not self._selected():
            return self._blocked("coach_bundle_not_selected", "off")
        if self.phase != "unmanaged" and self.block is not None:
            return self.block
        if state_gate()[0] != "active":
            return self._blocked("coach_state_provider_unavailable")
        if self.phase == "unmanaged":
            return self._blocked("capability_not_activated")
        return super().evaluate()

    def status(self) -> dict:
        status = super().status()
        if self.phase == "unmanaged":
            block = self.evaluate()
            assert block is not None
            return {**status, **block.payload()}
        return status


coach_seam = CoachSeam(COACH_DOMAIN, capability="Coach")
register_seam(coach_seam)


async def require_current(db: AsyncSession) -> SeamActivation:
    """Check current Coach ownership within the caller's canonical transaction.

    The caller still checks its principal, purpose and grant and fences its write
    with this activation's owner epoch. Selection does not grant data authority.
    """
    coach_seam.require()
    active = coach_seam.activation
    assert active is not None
    try:
        row = (await inventory(db)).get(COACH_DOMAIN)
    except CompositionBindingError as exc:
        raise CapabilityUnavailable(coach_seam._blocked(exc.reason_code)) from exc
    coach_seam.require()
    expected = CompositionDependency(COACH_DOMAIN, active.owner_kind, active.epoch, active.composition_digest)
    if coach_seam.activation != active or row is None or row.state != "ready" or _checked_row(row) != expected:
        raise CapabilityUnavailable(coach_seam._blocked("coach_owner_changed"))
    return active
