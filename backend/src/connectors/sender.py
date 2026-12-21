"""Connector drafts, exact approval and the send-once intent (#1309, slice 4; design §1.2, §3.2, §3.3).

One send is one durable job of kind ``connector_send_v1`` in the existing job
ledger (``seraph.tasks.v1``). There is no outbox table: the job's effect
ledger entry is the send-once intent (design question 5).

1. **Draft** (``create_draft``). The provider's ``draft`` builds the exact
   payload (pure: no provider write, no contact; drafts stay local, design
   question 11). The payload must use only the send capability's
   ``payload_fields``. Its digest is the sha256 of the canonical
   ``{connector, capability, payload}``. The job is admitted through
   ``admit_job``; inside that writer transaction its
   ``admission_authority_check`` re-checks the binding, the connection
   (``ready`` at the expected revision) and the grant of the send's
   ``effect_readback`` read (active at its revision, covering the readback
   selectors the draft names), encrypts the payload under the connection's
   data key (the vault key Disconnect shreds), writes one ``pending``
   ``ApprovalRequest`` bound to the exact scope (job, payload digest,
   capability, connection and grant revisions, manifest digest) and, **last**,
   asks the connectors seam. A refusal leaves no job, approval, key or contact.
   The job stays ``accepted``: that is the draft. The approval has no expiry.
2. **Approval, never blind.** ``draft_payload`` decrypts the exact payload
   for the owner to read. Approving a ``connector.send`` approval through any
   ``approval_repository`` decision (and so the generic approve route) needs
   that payload's digest back (``expected_payload_digest``); without it, or
   with another one, the approval stays pending. Denying needs nothing.
   Changing one character is a new draft, a new digest and a new approval.
   Every payload field named like an item selector (for example ``channel``)
   must be one of the readback selectors, which the grant covers
   (``connector_payload_outside_grant``), at draft time and again at send
   admission.
3. **Admission of the send** (``send_draft``). The accepted -> queued
   transition (``transition_job``'s ``queue_authority_check``, one writer
   transaction) re-checks the binding, connection, grant and payload digest,
   consumes the approval (``approval_repository.consume_exact_in_session``),
   writes the send-once intent (effect ``claimed``) and, last, asks the seam.
   A refusal rolls all of it back: the job stays ``accepted``, the approval
   stays ``approved``, no intent, lease, attempt or contact. ``transition_job``
   refuses any queueing of this kind without such a check (#1386 backstop).
4. **Run.** The queued job is claimed with a fenced lease
   (``FENCED_LEASE_JOB_KINDS``): validity is the owner and fencing token, never
   the wall clock. The provider's ``send`` gets a one-shot credential handle.
   Immediately before the one contact, inside the handle's writer
   transaction, the connection, the grant and the job's fence are re-checked
   and the intent is marked ``dispatched``. A Disconnect, grant revoke or
   takeover that commits first stops the contact; the job then ends
   ``failed`` with the intent ``not_sent``.
5. **Outcome.** A clear ``sent`` answer ends the job ``succeeded``; a clear
   ``rejected`` answer ``failed``. Anything else after the request may have
   left (an exception, ``in_doubt``, an invalid answer, cancellation) ends it
   ``unknown_external_effect`` with the effect ``unknown``. It is **never
   sent again**. One readback (``readback_send``) runs the manifest's
   ``effect_readback`` read as new admitted work (``run_read``, request key
   ``send-readback:<job>``, so it runs once). If the provider observes the
   effect, the send job becomes ``succeeded`` in the read's own adoption
   transaction; otherwise the observation is appended and the job stays
   ``unknown_external_effect`` for the operator. No generic transition or
   reconciliation takes a send out of ``unknown_external_effect``; only the
   operator does (slice 5): ``readback_send`` with a fresh ``readback_key``
   reads again, and ``record_send_verdict`` records "it was sent" or "it was
   not sent". Neither ever sends.

A crash after the intent but before the dispatch mark never sent anything:
boot recovery settles such a running job ``failed`` (intent ``not_sent``),
and a job left ``queued`` by a crash is picked up by the next ``send_draft``
call for it. After the dispatch mark, recovery settles ``unknown_external_effect``
and the readback resolves it. Disconnect cancels every draft and queued send
of the connection and denies their approvals unspent, in its first commit.

No timer, deadline, retry, model call or cost check. Importing this module
creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import logging
from typing import Any, Mapping, Protocol
import uuid

from src.utils.clock import get_clock

from .credentials import CredentialHandle, refusal_for
from .grants import ITEM_SELECTORS, canonical_selectors, grant_refusal, load_grant, within
from .runner import EffectProbe, ReadRequest, _binding_for, job_id_for as read_job_id_for, run_read
from .sdk import ConnectorBinding, ConnectorRefused, ConnectorTransport, OAuthEndpoints, resolve_binding
from .store import ConnectorOwner, begin_write, load_row, now

logger = logging.getLogger(__name__)

JOB_KIND = "connector_send_v1"
CAPABILITY_VERSION = "connector-send-v1"
APPROVAL_TOOL = "connector.send"
# Crash detection only: re-taken before every step while the fence is unchanged (``renew_fenced_lease``).
JOB_LEASE_SECONDS = 300
MAX_PAYLOAD_BYTES = 64 * 1024
MAX_PROVIDER_REF = 256
# The operator's "check again" key (slice 5); the read request key stays within 128 characters.
MAX_READBACK_KEY = 64
VERDICTS = frozenset({"sent", "not_sent"})
SEND_STATUSES = frozenset({"sent", "rejected", "in_doubt"})
# Effect statuses of the send-once intent. ``claimed`` is not a liability in the job ledger (nothing
# left Seraph yet, so the job can be claimed); ``dispatched`` and ``unknown`` are
# (``UNRESOLVED_EFFECT_STATUSES``): the request may have left.
INTENT, DISPATCHED, UNKNOWN = "claimed", "dispatched", "unknown"


# ------------------------------------------------------------------ the provider contract

@dataclass(frozen=True)
class DraftRequest:
    connection_id: str
    # The ``kind: draft`` capability; it names the send it drafts for.
    capability_id: str
    # The grant of the send's ``effect_readback`` read: the readback must be possible.
    grant_id: str
    expected_connection_revision: int
    expected_grant_revision: int
    # What the provider drafts from (for example a channel and a text); never stored as is.
    content: Mapping[str, Any] = field(repr=False)
    # The caller's idempotency key: the same key and payload replay, never draft again.
    request_key: str = ""


@dataclass(frozen=True)
class DraftContext:
    connector_id: str
    capability_id: str
    send_capability_id: str
    payload_fields: tuple[str, ...]

    def now(self) -> datetime:
        return get_clock().now(timezone.utc)


@dataclass(frozen=True)
class Draft:
    """The exact payload to send and the readback selectors that would observe it."""
    payload: Mapping[str, Any] = field(repr=False)
    readback_selectors: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ClaimedIntent:
    """What a provider's ``send`` gets: the admitted payload, after its intent was claimed."""
    job_id: str
    effect_id: str
    capability_id: str
    payload_digest: str
    payload: Mapping[str, Any] = field(repr=False)


@dataclass(frozen=True)
class SendContext:
    connector_id: str
    capability_id: str
    # One-shot: one contact, ever.
    credential: CredentialHandle = field(repr=False)

    def now(self) -> datetime:
        return get_clock().now(timezone.utc)


@dataclass(frozen=True)
class SendReceipt:
    # ``sent`` (the provider applied it), ``rejected`` (the provider clearly refused it, nothing
    # applied) or ``in_doubt`` (the answer does not say).
    status: str
    provider_ref: str | None = None


class ConnectorSender(Protocol):
    """The draft and send half of a connector provider (design §1.2); its ``read`` serves the readback."""
    connector_id: str

    def manifest(self) -> Any: ...

    async def draft(self, ctx: DraftContext, request: DraftRequest) -> Draft: ...

    async def send(self, ctx: SendContext, intent: ClaimedIntent) -> SendReceipt: ...

    async def read(self, ctx: Any, request: ReadRequest) -> Any: ...


@dataclass(frozen=True)
class DraftOutcome:
    job_id: str
    approval_id: str
    payload_digest: str
    status: str
    replayed: bool = False


@dataclass(frozen=True)
class SendOutcome:
    job_id: str
    # The send job's status: succeeded, failed, unknown_external_effect, cancelled, accepted, queued, running.
    status: str
    # The send-once intent: intent, dispatched, unknown, succeeded, rejected, not_sent (None before admission).
    effect: str | None
    replayed: bool = False
    # observed, not_observed, replayed, or a refusal code, when a readback was asked for.
    readback: str | None = None


class _SeamRefused(Exception):
    def __init__(self, block: Any):
        super().__init__(block.reason)
        self.block = block


# ------------------------------------------------------------------ helpers

def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def payload_digest(connector_id: str, capability_id: str, payload: Mapping[str, Any]) -> str:
    """What the exact approval binds: changing one character changes it."""
    return _sha({"connector_id": connector_id, "capability_id": capability_id, "payload": dict(payload)})


def job_id_for(owner: ConnectorOwner, connection_id: str, request_key: str) -> str:
    seed = f"{owner.principal_id}|{owner.session_id}|{connection_id}|{request_key}"
    return "connector-send:" + uuid.uuid5(uuid.NAMESPACE_URL, seed).hex


def approval_id_for(job_id: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, job_id + ":exact-approval"))


def effect_id_for(job_id: str) -> str:
    return f"{job_id}:send-once"


def idempotency_scope(connection_id: str) -> str:
    return f"connector-send:{connection_id}"


def _scope(inputs: Mapping[str, Any], job_id: str) -> dict[str, Any]:
    """The exact approval scope; its digest is the approval fingerprint's only argument."""
    return {"schema_version": 1, "job_id": job_id,
            **{key: inputs[key] for key in ("connector_id", "connection_id", "connection_revision", "capability_id",
                                             "payload_digest", "grant_id", "grant_revision",
                                             "readback_capability_id", "readback_selectors", "manifest_digest",
                                             "owner_principal_id", "operator_session_id")}}


def approval_fingerprint(inputs: Mapping[str, Any], job_id: str) -> str:
    from src.approval.repository import fingerprint_tool_call
    return fingerprint_tool_call(APPROVAL_TOOL, {"scope_digest": _sha(_scope(inputs, job_id))})


def _checked_text(value: Any, limit: int = 128) -> bool:
    return type(value) is str and 1 <= len(value) <= limit and all(32 < ord(char) < 127 for char in value)


def _checked_draft_request(request: Any) -> DraftRequest:
    if (not isinstance(request, DraftRequest)
            or not all(_checked_text(value) for value in (request.connection_id, request.capability_id,
                                                          request.grant_id, request.request_key))
            or any(type(value) is not int or value < 1
                   for value in (request.expected_connection_revision, request.expected_grant_revision))):
        raise ConnectorRefused("connector_draft_request_invalid")
    return request


# What a payload string may hold (review of #1411): an allowlist, so the operator reads on the
# approve surface exactly what is sent and nothing can ride along invisibly.
#
# * Letters, numbers, punctuation and symbols (categories L*, N*, P*, S*), the plain space,
#   tab and line feed. No other space or control; no carriage return, so a line break has one form.
# * Only NFC text: a composed and a decomposed accent look the same, so one of them is refused.
# * No look-alike letters from another script (``_look_alike``, #1423).
# * Combining marks (Mn, Mc, Me) only directly after a letter or number, at most two in a row
#   (marks that have no composed form). Never the invisible marks below.
# * U+FE0E / U+FE0F only directly after a pictographic character, and U+FE0F after 0-9, # or *
#   only when the keycap U+20E3 follows. Never after a letter, a joiner, another selector or a mark.
# * U+200D (zero-width joiner) only between two pictographic characters; the left one may carry
#   one U+FE0F or one skin-tone modifier (as in a heart on fire, or a family with skin tones).
# * Skin-tone modifiers U+1F3FB..U+1F3FF only directly after a pictographic character.
# * Regional indicators U+1F1E6..U+1F1FF only in pairs (flags).
# * Refused even though their category would pass: every Default_Ignorable_Code_Point (table
#   below), the Hangul fillers, the blank Braille pattern and a few other blank characters.
# * A ZWJ sequence has at most seven parts.
# * No space or tab at the end of a line: the approve view renders it as nothing, so it could
#   carry data unseen.
#
# Python's ``unicodedata`` has no Extended_Pictographic property, so ``_PICTOGRAPHIC`` is a
# small explicit table of the Unicode 15 Extended_Pictographic ranges (emoji-data.txt), coarse
# where whole blocks are pictographic. Characters outside it are still allowed as ordinary
# symbols; the table only decides where a joiner or a skin tone may go.
_PICTOGRAPHIC = (
    (0x00A9, 0x00A9), (0x00AE, 0x00AE), (0x203C, 0x203C), (0x2049, 0x2049), (0x2122, 0x2122),
    (0x2139, 0x2139), (0x2194, 0x2199), (0x21A9, 0x21AA), (0x231A, 0x231B), (0x2328, 0x2328),
    (0x2388, 0x2388), (0x23CF, 0x23CF), (0x23E9, 0x23F3), (0x23F8, 0x23FA), (0x24C2, 0x24C2),
    (0x25AA, 0x25AB), (0x25B6, 0x25B6), (0x25C0, 0x25C0), (0x25FB, 0x25FE), (0x2600, 0x27BF),
    (0x2934, 0x2935), (0x2B05, 0x2B07), (0x2B1B, 0x2B1C), (0x2B50, 0x2B50), (0x2B55, 0x2B55),
    (0x3030, 0x3030), (0x303D, 0x303D), (0x3297, 0x3297), (0x3299, 0x3299),
    (0x1F000, 0x1F0FF), (0x1F10D, 0x1F10F), (0x1F12F, 0x1F12F), (0x1F16C, 0x1F171),
    (0x1F17E, 0x1F17F), (0x1F18E, 0x1F18E), (0x1F191, 0x1F19A), (0x1F1AD, 0x1F1E5),
    (0x1F201, 0x1F20F), (0x1F21A, 0x1F21A), (0x1F22F, 0x1F22F), (0x1F232, 0x1F23A),
    (0x1F23C, 0x1F23F), (0x1F249, 0x1F3FA), (0x1F400, 0x1F53D), (0x1F546, 0x1F64F),
    (0x1F680, 0x1F6FF), (0x1F774, 0x1F77F), (0x1F7D5, 0x1F7FF), (0x1F80C, 0x1F80F),
    (0x1F848, 0x1F84F), (0x1F85A, 0x1F85F), (0x1F888, 0x1F88F), (0x1F8AE, 0x1F8FF),
    (0x1F90C, 0x1F93A), (0x1F93C, 0x1F945), (0x1F947, 0x1FAFF), (0x1FC00, 0x1FFFD),
)
_ZWJ = 0x200D
_SELECTORS = frozenset({0xFE0E, 0xFE0F})
_SKIN_TONES = range(0x1F3FB, 0x1F400)
_REGIONAL = range(0x1F1E6, 0x1F200)
# Letters and symbols by category that render as nothing.
_BLANK = frozenset({0x115F, 0x1160, 0x3164, 0xFFA0, 0x2800})
# Unicode Default_Ignorable_Code_Point (DerivedCoreProperties.txt, Unicode 15.1.0): characters
# that render as nothing. All are refused, except where a rule above allows one exactly
# (U+200D between pictographs, U+FE0E/FE0F after a pictograph or in a keycap).
_DEFAULT_IGNORABLE = (
    (0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160), (0x17B4, 0x17B5),
    (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F), (0x3164, 0x3164),
    (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF), (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A), (0xE0000, 0xE0FFF),
)
# Further characters that render as nothing but are not Default_Ignorable (review of #1411):
# U+16FE4 (Khitan small script filler), U+2D7F (Tifinagh consonant joiner) and U+1D159
# (musical symbol null notehead).
_ALSO_INVISIBLE = frozenset({0x16FE4, 0x2D7F, 0x1D159})
MAX_MARKS = 2
# A ZWJ sequence (pictograph, joiner, pictograph...) has at most this many parts.
MAX_ZWJ_PARTS = 7
_KEYCAP_BASES = frozenset(map(ord, "0123456789#*"))
_KEYCAP = 0x20E3


# Living scripts with letters drawn like Latin ones, by Unicode character name (Python has no Script
# property). Greek letters such as the mu in a unit or the omega in an ohm value are distinct and
# may stand next to Latin; only the look-alikes below count for Greek.
_LATIN_LIKE_SCRIPTS = ("CYRILLIC", "GREEK", "ARMENIAN", "CHEROKEE", "LISU", "CANADIAN", "TIFINAGH", "OSAGE")
# Scripts out of everyday use (UAX #31 Table 4) that share many Latin shapes: refused altogether.
_HISTORIC_SCRIPTS = ("COPTIC ", "OLD ITALIC ", "LYCIAN ", "LYDIAN ", "CARIAN ", "RUNIC ", "GOTHIC ", "DESERET ",
                     "ELBASAN ", "WARANG CITI ", "MEDEFAIDRIN ", "VITHKUQI ")
# Latin letters drawn like another Latin letter or a mark: script a and g, iotas, clicks, small capitals c o s u v w z.
_LATIN_LOOK_ALIKES = frozenset(map(chr, (
    0x0251, 0x0261, 0x0196, 0x0269, 0x01C0, 0x01C3, 0x1D04, 0x1D0F, 0xA731, 0x1D1C, 0x1D20, 0x1D21, 0x1D22)))
# Letters that most fonts draw exactly like a Latin letter (from UTS #39 confusables.txt), without marks.
_CYRILLIC_LOOK_ALIKES = frozenset(map(chr, (
    0x0405, 0x0406, 0x0408, 0x0410, 0x0412, 0x0415, 0x041A, 0x041C, 0x041D, 0x041E, 0x0420, 0x0421, 0x0422,
    0x0423, 0x0425, 0x0430, 0x0435, 0x043E, 0x0440, 0x0441, 0x0443, 0x0445, 0x0455, 0x0456, 0x0458, 0x04AE,
    0x04AF, 0x04BB, 0x04C0, 0x04CF, 0x0501, 0x050C, 0x051A, 0x051B, 0x051C, 0x051D)))
_GREEK_LOOK_ALIKES = frozenset(map(chr, (
    0x037F, 0x0391, 0x0392, 0x0395, 0x0396, 0x0397, 0x0399, 0x039A, 0x039C, 0x039D, 0x039F, 0x03A1, 0x03A4,
    0x03A5, 0x03A7, 0x03BD, 0x03BF, 0x03C1, 0x03C5, 0x03F2, 0x03F3, 0x03F9)))
_LOOK_ALIKES = {"CYRILLIC": _CYRILLIC_LOOK_ALIKES, "GREEK": _GREEK_LOOK_ALIKES, **{
    script: frozenset(map(chr, points)) for script, points in {
        "ARMENIAN": (0x053C, 0x0548, 0x054D, 0x054F, 0x0555, 0x0561, 0x0566, 0x0570, 0x0575, 0x0578, 0x057C, 0x057D,
                     0x0580, 0x0581, 0x0582, 0x0585),
        # Capitals; a small letter is judged by its capital, which has the same shape.
        "CHEROKEE": (0x13A0, 0x13A1, 0x13A2, 0x13A5, 0x13A9, 0x13AA, 0x13AB, 0x13AC, 0x13B3, 0x13B7, 0x13BB, 0x13BD,
                     0x13C0, 0x13C2, 0x13C3, 0x13CE, 0x13CF, 0x13D2, 0x13D4, 0x13D5, 0x13D9, 0x13DA, 0x13DE, 0x13DF,
                     0x13E2, 0x13E6, 0x13E7, 0x13EE, 0x13F3, 0x13F4),
        # Also the tone letters U+A4F8-A4FD, drawn like full stops, commas and colons.
        "LISU": (0xA4D0, 0xA4D1, 0xA4D2, 0xA4D3, 0xA4D4, 0xA4D6, 0xA4D7, 0xA4D9, 0xA4DA, 0xA4DC, 0xA4DD, 0xA4DF,
                 0xA4E0, 0xA4E1, 0xA4E2, 0xA4E3, 0xA4E6, 0xA4E7, 0xA4EA, 0xA4EB, 0xA4EC, 0xA4EE, 0xA4F0, 0xA4F2,
                 0xA4F3, 0xA4F4, *range(0xA4F8, 0xA4FE)),
        "CANADIAN": (0x142F, 0x144C, 0x146D, 0x146F, 0x148D, 0x14AA, 0x1541, 0x157C, 0x157D, 0x1587, 0x15AF, 0x15C5,
                     0x15DE, 0x15EA, 0x15F0, 0x15F7),
        "TIFINAGH": (0x2D39, 0x2D4F, 0x2D54, 0x2D55, 0x2D5D),
        "OSAGE": (0x104B4, 0x104C2, 0x104CE, 0x104EA, 0x104F6)}.items()}}
# Mathematical alphanumerics: whole alphabets that only restyle Latin, Greek and digits.
_MATH_ALPHANUMERIC = range(0x1D400, 0x1D800)


def _look_alike(value: str) -> bool:
    """True when a letter of ``value`` can pass for a letter of another script (#1423, after UTS #39).

    * A word that mixes look-alike scripts: "pay" with a Cyrillic a. Any letter of a script in
      ``_LATIN_LIKE_SCRIPTS`` beside a Latin one counts; for Greek only its look-alike letters do.
    * A word made only of one such script's look-alikes ("pay" entirely in Cyrillic), unless another
      word of the same text, in that script alone, has a distinct letter: then the script is in use.
      One Greek letter is a symbol (a mu, a delta), not Greek in use. So a short text whose every
      letter is a look-alike is refused even when it is a real word.
    * A character that only restyles or joins Latin letters or digits: mathematical alphanumerics,
      Roman numeral characters, ligatures; and ``_LATIN_LOOK_ALIKES``.
    * Any letter of a script in ``_HISTORIC_SCRIPTS``.
    """
    import unicodedata
    words: list[dict[str, set[str]]] = [{}]
    for char in unicodedata.normalize("NFD", value):  # so an accented look-alike is judged by its letter
        if ord(char) in _MATH_ALPHANUMERIC or char in _LATIN_LOOK_ALIKES:
            return True
        category = unicodedata.category(char)[0]
        if (category in {"L", "N"} and not _pictographic(ord(char))
                and unicodedata.decomposition(char).startswith(("<compat>", "<font>"))
                and any(part.isascii() and part.isalnum() for part in unicodedata.normalize("NFKD", char))):
            return True
        if category == "L":
            name = unicodedata.name(char, "")
            if name.startswith(_HISTORIC_SCRIPTS):
                return True
            script = next((item for item in ("LATIN", *_LATIN_LIKE_SCRIPTS) if item in name.split()[:2]), None)
            if script is not None:
                words[-1].setdefault(script, set()).add(char.upper() if script == "CHEROKEE" else char)
        elif category not in {"M", "N"} and words[-1]:
            words.append({})
    in_use = {script for word in words if len(word) == 1 for script, letters in word.items()
              if script in _LOOK_ALIKES and not letters <= _LOOK_ALIKES[script]
              and (script != "GREEK" or len(letters) > 1)}
    for word in words:
        mixed = {script for script, letters in word.items() if script != "GREEK" or letters & _GREEK_LOOK_ALIKES}
        if len(mixed) > 1:
            return True
        if len(word) == 1:
            (script, letters), = word.items()
            if script in _LOOK_ALIKES and letters <= _LOOK_ALIKES[script] and script not in in_use:
                return True
    return False


def _pictographic(point: int) -> bool:
    return any(low <= point <= high for low, high in _PICTOGRAPHIC)


def _ignorable(point: int) -> bool:
    return point in _ALSO_INVISIBLE or any(low <= point <= high for low, high in _DEFAULT_IGNORABLE)


def _visible_text(value: str) -> bool:
    """True when every character of ``value`` is one the operator can see (the allowlist above).

    Residual, by design, about 2 to 2.6 bits per visible emoji: after a pictograph with no variation
    sequence, no selector, U+FE0E and U+FE0F look the same (about 1.6 bits), and an optional U+200D
    between two emoji that do not form one glyph adds about one more. Also a word of only look-alike
    letters in a text that really uses that script, and characters that merely resemble each other
    (l, I and 1; the micro sign and mu; kinds of dash or quote; full-width letters; look-alikes
    outside the tables above). Everything else hidden is refused.
    """
    import unicodedata
    # What came before: "base", "pict", "symbol", "mark", "selector", "keycap_selector", "zwj",
    # "tone", "space", "line".
    previous = None
    previous_point = None
    selector_on_pict = False
    marks = 0
    zwj_parts = 0
    open_flag = False
    length = len(value)
    for index, char in enumerate(value):
        point = ord(char)
        if open_flag and point not in _REGIONAL:
            return False  # a lone regional indicator
        if previous == "keycap_selector" and point != _KEYCAP:
            return False  # U+FE0F after 0-9, # or * belongs to a keycap only
        if char == "\n":
            if previous == "space":
                return False  # trailing space or tab before a line break
            previous, marks = "line", 0
            continue
        if char == " " or char == "\t":
            previous, marks = "space", 0
            continue
        if point in _SELECTORS:
            if previous == "pict":
                selector_on_pict = point == 0xFE0F
                previous, marks = "selector", 0
                continue
            if point == 0xFE0F and previous_point in _KEYCAP_BASES and previous == "base_keycap":
                previous, marks = "keycap_selector", 0
                previous_point = point
                continue
            return False  # after a letter, digit, mark, joiner or another selector
        if point == _KEYCAP:
            if previous == "keycap_selector" or (previous == "base_keycap" and previous_point in _KEYCAP_BASES):
                previous, marks, previous_point = "symbol", 0, point
                continue
            return False
        if point == _ZWJ:
            left = previous in {"pict", "tone"} or (previous == "selector" and selector_on_pict)
            if not left or index + 1 >= length or not _pictographic(ord(value[index + 1])):
                return False
            if zwj_parts >= MAX_ZWJ_PARTS:
                return False
            previous, marks, previous_point = "zwj", 0, point
            continue
        if point in _SKIN_TONES:
            if previous != "pict":
                return False
            previous, marks, previous_point = "tone", 0, point
            continue
        if point in _REGIONAL:
            open_flag = not open_flag
            previous, marks, previous_point = "symbol", 0, point
            continue
        if point in _BLANK or _ignorable(point):
            return False
        category = unicodedata.category(char)
        if category[0] == "M":
            if previous not in {"base", "base_keycap", "mark"} or marks >= MAX_MARKS:
                return False
            previous, marks, previous_point = "mark", marks + 1, point
            continue
        if category[0] in {"L", "N"} or point in _KEYCAP_BASES:
            # "base_keycap": a digit, # or * that may start a keycap (it is also a plain base).
            previous = "base_keycap" if point in _KEYCAP_BASES else "base"
            marks, previous_point = 0, point
            continue
        if category[0] in {"P", "S"}:
            if _pictographic(point):
                zwj_parts = zwj_parts + 1 if previous == "zwj" else 1
                if zwj_parts > MAX_ZWJ_PARTS:
                    return False
                previous = "pict"
            else:
                previous = "symbol"
            marks, previous_point = 0, point
            continue
        return False  # other spaces, controls, format characters, private use, unassigned
    return not open_flag and previous not in {"space", "keycap_selector"}


def _text_refusal(value: str) -> str | None:
    """Why a payload string is refused, as a fixed code that says what to change; ``None`` when it may be sent."""
    import unicodedata
    if "\r" in value:
        return "connector_draft_carriage_return"
    if not unicodedata.is_normalized("NFC", value):
        return "connector_draft_not_normalized"
    if not _visible_text(value):
        return "connector_draft_invalid"
    return "connector_draft_look_alike" if _look_alike(value) else None


def _checked_payload(capability: Any, payload: Any) -> dict[str, Any]:
    """Only the send's declared payload fields, each a JSON scalar with no hidden characters; bounded."""
    if (not isinstance(payload, Mapping) or not payload
            or any(type(key) is not str or key not in capability.payload_fields for key in payload)
            or any(value is not None and type(value) not in (str, int, bool) for value in payload.values())):
        raise ConnectorRefused("connector_draft_invalid")
    for value in payload.values():
        refusal = _text_refusal(value) if type(value) is str else None
        if refusal is not None:
            raise ConnectorRefused(refusal)
    checked = {key: payload[key] for key in sorted(payload)}
    try:
        size = len(_canonical(checked).encode())
    except (TypeError, ValueError):
        raise ConnectorRefused("connector_draft_invalid") from None
    if size > MAX_PAYLOAD_BYTES:
        raise ConnectorRefused("connector_draft_invalid")
    return checked


def _payload_within(capability: Any, payload: Mapping[str, Any], readback_selectors: Mapping[str, Any]) -> None:
    """Where the payload goes must be inside what the readback (and so the grant) covers.

    The send capability's ``target_fields`` (manifest, slice 5) name where the
    effect goes with item selector names (``channel``, ``label``,
    ``conversation``, ``calendar``, ``repository``). Each must be present in the
    payload and be one of the draft's readback selector values; the readback
    selectors are in turn checked against the grant inside the admitting
    transaction. Any other payload field named like an item selector is
    checked the same way. A payload aimed at a place the operator never
    granted, or that does not say where it goes, is refused
    (``connector_payload_outside_grant``).
    """
    for name in capability.target_fields:
        value = payload.get(name)
        if value is None or name not in readback_selectors or value not in readback_selectors[name]:
            raise ConnectorRefused("connector_payload_outside_grant")
    for name, value in payload.items():
        if name in ITEM_SELECTORS and (name not in readback_selectors or value not in readback_selectors[name]):
            raise ConnectorRefused("connector_payload_outside_grant")


def _effects(run: Any) -> list[dict[str, Any]]:
    try:
        value = json.loads(run.effect_receipts_json or "[]")
    except (TypeError, ValueError):
        raise ConnectorRefused("connector_send_intent_changed") from None
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ConnectorRefused("connector_send_intent_changed")
    return value


def _send_effect(run: Any, effects: list[dict[str, Any]]) -> dict[str, Any] | None:
    effect_id = effect_id_for(run.run_identity)
    matches = [item for item in effects if item.get("effect_id") == effect_id]
    return matches[0] if len(matches) == 1 else None


def _state(run: Any) -> tuple[dict[str, Any], str]:
    """The send binding and payload ciphertext the draft admission wrote, checked against the job's input digest."""
    from src.workflows.job_runtime import _digest
    try:
        context = json.loads(run.checkpoint_context_json or "{}")
        send = context["connector_send"]
        inputs, cipher = send["binding"], send["payload_cipher"]
    except (TypeError, ValueError, KeyError):
        raise ConnectorRefused("connector_draft_changed") from None
    if (context.get("schema_version") != 1 or not isinstance(inputs, dict) or type(cipher) is not str
            or _digest(inputs) != run.input_digest or run.job_kind != JOB_KIND):
        raise ConnectorRefused("connector_draft_changed")
    return inputs, cipher


async def _load_run(db: Any, job_id: str) -> Any:
    from sqlalchemy import select
    from src.db.models import WorkflowRunState
    return (await db.execute(select(WorkflowRunState).where(WorkflowRunState.run_identity == job_id)
                             .execution_options(populate_existing=True))).scalars().first()


def _owned(run: Any, owner: ConnectorOwner) -> bool:
    """Drafting, approving, sending and discarding stay bound to the operator session that drafted."""
    return (run is not None and run.job_kind == JOB_KIND and run.owner_principal_id == owner.principal_id
            and run.operator_session_id == owner.session_id)


def _owned_by_principal(run: Any, owner: ConnectorOwner) -> bool:
    """Listing a send, its verdict and "check again" never send, so any session of the owner may (slice 5).

    A send whose outcome is unknown is never stranded by a new sign-in.
    """
    return run is not None and run.job_kind == JOB_KIND and run.owner_principal_id == owner.principal_id


def _seal(data_key: str, job_id: str, digest: str, payload: Mapping[str, Any]) -> str:
    from cryptography.fernet import Fernet
    return Fernet(data_key.encode()).encrypt(
        _canonical({"job_id": job_id, "payload_digest": digest, "payload": dict(payload)}).encode()).decode()


def _open(data_key: str, cipher: str, job_id: str, inputs: Mapping[str, Any]) -> dict[str, Any]:
    from cryptography.fernet import Fernet, InvalidToken
    try:
        sealed = json.loads(Fernet(data_key.encode()).decrypt(cipher.encode()).decode())
    except (InvalidToken, ValueError, TypeError):
        raise ConnectorRefused("connector_draft_changed") from None
    if (not isinstance(sealed, dict) or sealed.get("job_id") != job_id
            or sealed.get("payload_digest") != inputs["payload_digest"] or not isinstance(sealed.get("payload"), dict)
            or payload_digest(inputs["connector_id"], inputs["capability_id"], sealed["payload"])
            != inputs["payload_digest"]):
        raise ConnectorRefused("connector_draft_changed")
    return sealed["payload"]


async def _payload_in(db: Any, owner: ConnectorOwner, connection: Any, job_id: str, cipher: str,
                      inputs: Mapping[str, Any]) -> dict[str, Any]:
    from .evidence import _data_key_in
    data_key = await _data_key_in(db, connection, owner.principal_id, create=False)
    if data_key is None:
        raise ConnectorRefused("connector_credential_revoked")  # shredded by Disconnect
    return _open(data_key, cipher, job_id, inputs)


def _authority_refusal(row: Any, grant: Any, owner: ConnectorOwner, binding: ConnectorBinding,
                       inputs: Mapping[str, Any]) -> str | None:
    """The connection and the readback grant still admit this exact draft."""
    code = refusal_for(row, owner, binding, inputs["connection_revision"])
    if code is None:
        code = grant_refusal(grant, row, owner, expected_revision=inputs["grant_revision"],
                             capability_id=inputs["readback_capability_id"])
    if code is None and not within(inputs["readback_selectors"], json.loads(grant.selectors_json)):
        code = "connector_selectors_outside_grant"
    return code


async def _update_run(db: Any, run: Any, conditions: list[Any], values: dict[str, Any], *, bump: bool = True) -> bool:
    from sqlalchemy import update
    from src.db.models import WorkflowRunState
    if bump:
        values = {**values, "revision": WorkflowRunState.revision + 1, "updated_at": now()}
    result = await db.execute(update(WorkflowRunState).where(
        WorkflowRunState.run_identity == run.run_identity, WorkflowRunState.revision == run.revision,
        WorkflowRunState.status == run.status, *conditions).values(**values)
        .execution_options(synchronize_session=False))
    return result.rowcount == 1


# ------------------------------------------------------------------ draft

async def create_draft(owner: ConnectorOwner, connector_id: str, request: DraftRequest, *,
                       provider: ConnectorSender) -> DraftOutcome:
    """Build the exact payload and admit it as a local draft with a pending exact approval; contacts nothing."""
    from src.db.models import ApprovalRequest
    from src.runtime_plugins.connectors_seam import UNAVAILABLE_CODE, connectors_seam
    from src.workflows.job_runtime import (DurableJobIdempotencyConflict, DurableJobIdentity, DurableJobSpec,
                                           _digest, durable_job_repository)
    from .connections import _record_seam
    from .evidence import _data_key_in

    request = _checked_draft_request(request)
    binding = _binding_for(connector_id, provider)
    manifest = binding.manifest
    draft_capability = manifest.capability(request.capability_id)
    if draft_capability is None or draft_capability.kind != "draft":
        raise ConnectorRefused("connector_capability_not_draftable")
    send_capability = manifest.capability(draft_capability.drafts_for)
    readback_capability = manifest.capability(send_capability.readback)
    context = DraftContext(connector_id, draft_capability.capability_id, send_capability.capability_id,
                           send_capability.payload_fields)
    try:
        draft = await provider.draft(context, request)
    except ConnectorRefused:
        raise
    except Exception:  # noqa: BLE001 - a provider fault drafts nothing
        raise ConnectorRefused("connector_draft_failed") from None
    if not isinstance(draft, Draft):
        raise ConnectorRefused("connector_draft_invalid")
    payload = _checked_payload(send_capability, draft.payload)
    readback_selectors = canonical_selectors(readback_capability, draft.readback_selectors)
    _payload_within(send_capability, payload, readback_selectors)
    digest = payload_digest(connector_id, send_capability.capability_id, payload)

    job_id = job_id_for(owner, request.connection_id, request.request_key)
    approval_id = approval_id_for(job_id)
    inputs = {"schema_version": 1, "connector_id": connector_id, "connection_id": request.connection_id,
              "connection_revision": request.expected_connection_revision,
              "draft_capability_id": draft_capability.capability_id, "capability_id": send_capability.capability_id,
              "readback_capability_id": readback_capability.capability_id, "grant_id": request.grant_id,
              "grant_revision": request.expected_grant_revision, "readback_selectors": readback_selectors,
              "payload_digest": digest, "manifest_digest": binding.digest, "approval_id": approval_id,
              "owner_principal_id": owner.principal_id, "operator_session_id": owner.session_id}
    authority = {"capability_id": send_capability.capability_id, "owner_kind": "user",
                 "principal": owner.principal_id, "session_id": owner.session_id,
                 "operator_session_id": owner.session_id, "connector_id": connector_id,
                 "connection_id": request.connection_id, "connection_revision": request.expected_connection_revision,
                 "grant_id": request.grant_id, "grant_revision": request.expected_grant_revision,
                 "manifest_digest": binding.digest, "payload_digest": digest, "approval_id": approval_id}
    spec = DurableJobSpec(
        identity=DurableJobIdentity(job_id=job_id, owner_kind="user", owner_principal_id=owner.principal_id,
                                    job_kind=JOB_KIND, capability_version=CAPABILITY_VERSION,
                                    idempotency_scope=idempotency_scope(request.connection_id),
                                    idempotency_key=request.request_key),
        inputs=inputs, session_id=owner.session_id, operator_session_id=owner.session_id,
        conversation_id=owner.session_id, priority=60, declared_authority=authority, max_attempts=1,
        run_fingerprint=_digest(inputs))

    async def admission(db: Any, run: Any) -> None:
        # Inside admit_job's writer transaction (BEGIN IMMEDIATE), after its last other await.
        if resolve_binding(connector_id).digest != binding.digest:
            raise ConnectorRefused("connector_manifest_changed")
        row = await load_row(db, request.connection_id)
        grant = await load_grant(db, request.grant_id)
        code = refusal_for(row, owner, binding, request.expected_connection_revision)
        if code is None:
            code = _authority_refusal(row, grant, owner, binding, inputs)
        if code is not None:
            raise ConnectorRefused(code)
        # The draft stays local, encrypted under the connection's data key (shredded by Disconnect).
        data_key = await _data_key_in(db, row, owner.principal_id, create=True)
        run.checkpoint_context_json = _canonical({"schema_version": 1, "connector_send": {
            "binding": inputs, "payload_cipher": _seal(data_key, job_id, digest, payload)}})
        scope = _scope(inputs, job_id)
        db.add(ApprovalRequest(
            id=approval_id, session_id=owner.session_id, conversation_id=owner.session_id,
            thread_id=owner.session_id, owner_principal_id=owner.principal_id, operator_session_id=owner.session_id,
            channel="web", transport="rest", correlation_id=f"connector-send:{job_id}", attachment_refs_json="[]",
            action="send", expires_at=None, tool_name=APPROVAL_TOOL, risk_level="high", status="pending",
            fingerprint=approval_fingerprint(inputs, job_id),
            summary=f"Send this exact {manifest.display_name} message? It goes once.",
            details_json=json.dumps({"approval_scope": scope, "scope_digest": _sha(scope), "approval_id": approval_id,
                                     "durable_job_id": job_id, "connector_id": connector_id,
                                     "capability_id": send_capability.capability_id, "payload_digest": digest,
                                     "attachment_refs": []}, sort_keys=True)))
        # The seam admission check: the last step before the insert commits.
        block = connectors_seam.evaluate()
        if block is not None:
            raise _SeamRefused(block)

    try:
        admitted = await durable_job_repository.admit_job(spec, admission_authority_check=admission)
    except _SeamRefused as refused:
        await _record_seam(connector_id, refused.block)
        raise ConnectorRefused(UNAVAILABLE_CODE) from None
    except DurableJobIdempotencyConflict:
        raise ConnectorRefused("connector_draft_key_conflict") from None
    if admitted.get("receipt", {}).get("status") == "deduped":
        job = await durable_job_repository.get_job(job_id) or {}
        return DraftOutcome(job_id, approval_id, digest, str(job.get("status") or ""), replayed=True)
    await _record_seam(connector_id, None)
    return DraftOutcome(job_id, approval_id, digest, str(admitted.get("status") or "accepted"))


async def _cancel_unsent_in(db: Any, run: Any, reason: str) -> bool:
    """A draft (``accepted``) or an unclaimed send (``queued``): cancel it and deny its approval unspent."""
    from sqlalchemy import update
    from src.db.models import ApprovalRequest, WorkflowRunState
    if run.status not in {"accepted", "queued"} or run.lease_owner is not None:
        return False
    effects = _effects(run)
    if run.status == "queued":
        effect = _send_effect(run, effects)
        if effect is None or effect.get("status") != INTENT:
            return False
        effect.update(status="not_sent", details={**effect.get("details", {}), "never_contacted": True})
    cancelled = await _update_run(db, run, [WorkflowRunState.lease_owner.is_(None)], {
        "status": "cancelled", "failure_reason": reason, "finished_at": now(),
        "effect_receipts_json": _canonical(effects)})
    if cancelled:
        await db.execute(update(ApprovalRequest).where(
            ApprovalRequest.id == approval_id_for(run.run_identity), ApprovalRequest.tool_name == APPROVAL_TOOL,
            ApprovalRequest.status.in_(("pending", "approved"))).values(status="denied", resolved_at=now())
            .execution_options(synchronize_session=False))
    return cancelled


@dataclass(frozen=True)
class DraftView:
    """What an approve surface shows the operator: the exact payload and the digest it must pass back."""
    job_id: str
    approval_id: str
    capability_id: str
    payload_digest: str
    payload: Mapping[str, Any] = field(repr=False)


async def draft_payload(owner: ConnectorOwner, job_id: str) -> DraftView:
    """Decrypt one owned draft's exact payload for display (no blind approvals); contacts nothing.

    The approve decision for a ``connector.send`` approval must carry this
    ``payload_digest`` (``approval_repository.resolve*``'s
    ``expected_payload_digest``), so the operator approves only what was shown.
    Refuses another owner's job (``connector_send_not_found``) and a draft
    whose key Disconnect shredded (``connector_credential_revoked``).
    """
    from src.db.engine import get_session
    async with get_session() as db:
        run = await _load_run(db, job_id)
        if not _owned(run, owner):
            raise ConnectorRefused("connector_send_not_found")
        inputs, cipher = _state(run)
        row = await load_row(db, inputs["connection_id"])
        if row is None or row.owner_principal_id != owner.principal_id:
            raise ConnectorRefused("connector_send_not_found")
        payload = await _payload_in(db, owner, row, job_id, cipher, inputs)
    return DraftView(job_id, inputs["approval_id"], inputs["capability_id"], inputs["payload_digest"], payload)


async def discard_draft(owner: ConnectorOwner, job_id: str) -> SendOutcome:
    """The operator drops a draft that was not sent; its approval is denied unspent. Contacts nothing."""
    from src.db.engine import get_session
    async with get_session() as db:
        await begin_write(db)
        run = await _load_run(db, job_id)
        if not _owned(run, owner):
            raise ConnectorRefused("connector_send_not_found")
        if run.status == "accepted" and not await _cancel_unsent_in(db, run, "connector_draft_discarded"):
            raise ConnectorRefused("connector_send_intent_changed")
    return await _outcome(owner, job_id, replayed=False)


async def cancel_connection_sends_in(db: Any, connection_id: str) -> int:
    """Inside Disconnect's first transaction: every draft and unclaimed send of the connection is cancelled."""
    from sqlalchemy import select
    from src.db.models import WorkflowRunState
    runs = (await db.execute(select(WorkflowRunState).where(
        WorkflowRunState.job_kind == JOB_KIND, WorkflowRunState.idempotency_scope == idempotency_scope(connection_id),
        WorkflowRunState.status.in_(("accepted", "queued"))).execution_options(populate_existing=True)
    )).scalars().all()
    count = 0
    for run in runs:
        count += await _cancel_unsent_in(db, run, "connector_connection_revoked")
    return count


# ------------------------------------------------------------------ send

async def _outcome(owner: ConnectorOwner, job_id: str, *, replayed: bool, readback: str | None = None) -> SendOutcome:
    from src.db.engine import get_session
    async with get_session() as db:
        run = await _load_run(db, job_id)
        if not _owned_by_principal(run, owner):
            raise ConnectorRefused("connector_send_not_found")
        effect = _send_effect(run, _effects(run))
        return SendOutcome(job_id, run.status, None if effect is None else effect.get("status"), replayed=replayed,
                           readback=readback)


async def _admit_send(owner: ConnectorOwner, connector_id: str, binding: ConnectorBinding, job_id: str,
                      revision: int) -> int | None:
    """Accepted -> queued: consume the approval and claim the send-once intent; None if another call won."""
    from src.approval.repository import approval_repository
    from src.db.models import ApprovalRequest, WorkflowRunState
    from src.runtime_plugins.connectors_seam import UNAVAILABLE_CODE, connectors_seam
    from src.workflows.job_runtime import DurableJobError, durable_job_repository
    from .connections import _record_seam

    async def admission(db: Any, run: Any) -> None:
        # Inside transition_job's writer transaction, after its last other await.
        if not _owned(run, owner):
            raise ConnectorRefused("connector_send_not_found")
        inputs, cipher = _state(run)
        if _effects(run):
            raise ConnectorRefused("connector_send_intent_changed")
        if inputs["manifest_digest"] != binding.digest or resolve_binding(connector_id).digest != binding.digest:
            raise ConnectorRefused("connector_manifest_changed")
        from .sdk import native_writes_enabled

        if not native_writes_enabled(connector_id):
            raise ConnectorRefused("connector_writes_disabled")
        row = await load_row(db, inputs["connection_id"])
        grant = await load_grant(db, inputs["grant_id"])
        code = refusal_for(row, owner, binding, inputs["connection_revision"])
        if code is None:
            code = _authority_refusal(row, grant, owner, binding, inputs)
        if code is not None:
            raise ConnectorRefused(code)
        # The sealed payload still has its digest, and still aims inside the grant.
        send_capability = binding.manifest.capability(inputs["capability_id"])
        if send_capability is None or send_capability.kind not in {"send", "write"}:
            raise ConnectorRefused("connector_manifest_changed")
        _payload_within(send_capability, await _payload_in(db, owner, row, job_id, cipher, inputs),
                        inputs["readback_selectors"])
        approval = await db.get(ApprovalRequest, inputs["approval_id"], populate_existing=True)
        if approval is None or approval.tool_name != APPROVAL_TOOL:
            raise ConnectorRefused("connector_send_approval_unavailable")
        if approval.status == "pending":
            raise ConnectorRefused("connector_send_not_approved")
        if (approval.fingerprint != approval_fingerprint(inputs, job_id)
                or approval.owner_principal_id != owner.principal_id
                or approval.operator_session_id != owner.session_id):
            raise ConnectorRefused("connector_send_approval_changed")
        # Spent in this transaction: a refusal below rolls it back to approved.
        if not await approval_repository.consume_exact_in_session(
                db, approval.id, tool_name=APPROVAL_TOOL, fingerprint=approval.fingerprint,
                owner_principal_id=owner.principal_id, operator_session_id=owner.session_id):
            raise ConnectorRefused("connector_send_approval_unavailable")
        intent = {"effect_id": effect_id_for(job_id), "receipt_kind": "write", "effect_type": "connector_send",
                  "status": INTENT, "target_path": f"connector-send/{inputs['connection_id']}/{job_id}",
                  "target_digest": inputs["payload_digest"], "approval_id": approval.id,
                  "details": {"capability_id": inputs["capability_id"],
                              "connection_revision": inputs["connection_revision"]}}
        # The send-once intent, in the same commit; transition_job's own update then bumps the revision.
        if not await _update_run(db, run, [WorkflowRunState.effect_receipts_json == run.effect_receipts_json],
                                 {"effect_receipts_json": _canonical([intent])}, bump=False):
            raise ConnectorRefused("connector_send_intent_changed")
        # The seam admission check: the last step before the commit that admits the send.
        block = connectors_seam.evaluate()
        if block is not None:
            raise _SeamRefused(block)

    try:
        queued = await durable_job_repository.transition_job(job_id, "queued", expected_state="accepted",
                                                             expected_revision=revision,
                                                             queue_authority_check=admission)
    except _SeamRefused as refused:
        await _record_seam(connector_id, refused.block)
        raise ConnectorRefused(UNAVAILABLE_CODE) from None
    except DurableJobError:
        return None  # another call admitted (or cancelled) it first; nothing was spent here
    await _record_seam(connector_id, None)
    return int(queued["revision"])


async def send_draft(owner: ConnectorOwner, connector_id: str, job_id: str, *, provider: ConnectorSender,
                     transport: ConnectorTransport, endpoints: OAuthEndpoints) -> SendOutcome:
    """Send one approved draft at most once; an unclear outcome is read back, never re-sent."""
    from src.db.engine import get_session
    from src.workflows.job_runtime import DurableJobError, durable_job_repository

    binding = _binding_for(connector_id, provider)
    async with get_session() as db:
        run = await _load_run(db, job_id)
        if not _owned(run, owner):
            raise ConnectorRefused("connector_send_not_found")
        inputs, _cipher = _state(run)
        status, revision, effects = run.status, run.revision, _effects(run)
    if inputs["connector_id"] != connector_id:
        raise ConnectorRefused("connector_send_not_found")
    if inputs["manifest_digest"] != binding.digest:
        raise ConnectorRefused("connector_manifest_changed")
    if status == "accepted":
        queued_revision = await _admit_send(owner, connector_id, binding, job_id, revision)
        if queued_revision is None:
            return await _outcome(owner, job_id, replayed=True)
    elif status == "queued" and len(effects) == 1 and effects[0].get("status") == INTENT:
        # Admitted, then left before its claim (a crash, or another call between its two steps): no contact
        # happened; whoever claims it first runs it.
        queued_revision = revision
    else:
        return await _outcome(owner, job_id, replayed=True)

    lease_owner = f"connector-send:{owner.principal_id}:{job_id}"
    try:
        claimed = await durable_job_repository.claim_job(job_id, owner=lease_owner, lease_seconds=JOB_LEASE_SECONDS,
                                                         expected_revision=queued_revision)
    except DurableJobError:
        return await _outcome(owner, job_id, replayed=True)  # another call claimed it, or Disconnect cancelled it
    fence = claimed["lease"]["fencing_token"]
    await _run_send(owner, binding, job_id, inputs, lease_owner, fence, provider=provider, transport=transport,
                    endpoints=endpoints)
    final = await _outcome(owner, job_id, replayed=False)
    if final.status == "unknown_external_effect":
        return await readback_send(owner, connector_id, job_id, provider=provider, transport=transport,
                                   endpoints=endpoints)
    return final


async def _settle(job_id: str, lease_owner: str, fence: int, *, status: str, reason: str | None, effect_status: str,
                  details: Mapping[str, Any] | None = None, provider_ref: str | None = None) -> bool:
    """Record the send's outcome while this owner still holds its fence; False after a takeover."""
    from src.db.engine import get_session
    from src.db.models import WorkflowRunState
    from src.workflows.job_runtime import _digest
    async with get_session() as db:
        await begin_write(db)
        run = await _load_run(db, job_id)
        if run is None or run.status != "running" or run.lease_owner != lease_owner or run.fencing_token != fence:
            return False
        effects = _effects(run)
        effect = _send_effect(run, effects)
        if effect is None or effect.get("status") not in {INTENT, DISPATCHED}:
            return False
        effect.update(status=effect_status, details={**effect.get("details", {}), **(details or {})})
        if provider_ref is not None:
            effect["provider_ref"] = provider_ref
        values: dict[str, Any] = {"status": status, "failure_reason": reason, "lease_owner": None,
                                  "lease_expires_at": None, "heartbeat_at": now(),
                                  "finished_at": now() if status in {"succeeded", "failed"} else None,
                                  "effect_receipts_json": _canonical(effects)}
        if status == "succeeded":
            values.update(result_summary="connector send delivered",
                          result_digest=_digest({"payload_digest": effect.get("target_digest"),
                                                 "provider_ref": provider_ref}))
        return await _update_run(db, run, [WorkflowRunState.lease_owner == lease_owner,
                                           WorkflowRunState.fencing_token == fence], values)


def _receipt(value: Any) -> SendReceipt | None:
    if (not isinstance(value, SendReceipt) or value.status not in SEND_STATUSES
            or (value.provider_ref is not None and not _checked_text(value.provider_ref, MAX_PROVIDER_REF))):
        return None
    return value


async def _run_send(owner: ConnectorOwner, binding: ConnectorBinding, job_id: str, inputs: Mapping[str, Any],
                    lease_owner: str, fence: int, *, provider: ConnectorSender, transport: ConnectorTransport,
                    endpoints: OAuthEndpoints) -> None:
    """The claimed send: one contact at most, then its outcome under the fence."""
    from src.db.engine import get_session
    from src.db.models import WorkflowRunState
    from src.workflows.job_runtime import DurableJobError, durable_job_repository

    async def renew() -> None:
        try:
            await durable_job_repository.renew_fenced_lease(job_id, owner=lease_owner, fencing_token=fence,
                                                            lease_seconds=JOB_LEASE_SECONDS)
        except DurableJobError:
            raise ConnectorRefused("connector_send_lease_lost") from None

    async def still_granted(db: Any) -> str | None:
        row = await load_row(db, inputs["connection_id"])
        grant = await load_grant(db, inputs["grant_id"])
        return _authority_refusal(row, grant, owner, binding, inputs)

    async def dispatch(db: Any) -> None:
        # Inside the handle's last writer transaction, after the connection and grant checks: the
        # intent becomes ``dispatched`` in this commit, and only then does the request leave.
        run = await _load_run(db, job_id)
        if run is None or run.status != "running" or run.lease_owner != lease_owner or run.fencing_token != fence:
            raise ConnectorRefused("connector_send_lease_lost")
        effects = _effects(run)
        effect = _send_effect(run, effects)
        if len(effects) != 1 or effect is None or effect.get("status") != INTENT:
            raise ConnectorRefused("connector_send_intent_changed")
        effect.update(status=DISPATCHED, details={**effect.get("details", {}), "contact_may_have_occurred": True})
        if not await _update_run(db, run, [WorkflowRunState.lease_owner == lease_owner,
                                           WorkflowRunState.fencing_token == fence],
                                 {"effect_receipts_json": _canonical(effects)}):
            raise ConnectorRefused("connector_send_lease_lost")

    async def not_sent(code: str) -> None:
        if not await _settle(job_id, lease_owner, fence, status="failed", reason=code, effect_status="not_sent",
                             details={"never_contacted": True}):
            logger.warning("Connector send job %s was taken over before it could be marked failed (%s)", job_id, code)

    try:
        await renew()
        async with get_session() as db:
            run = await _load_run(db, job_id)
            _inputs, cipher = _state(run)
            payload = await _payload_in(db, owner, await load_row(db, inputs["connection_id"]), job_id, cipher, inputs)
    except ConnectorRefused as refused:
        await not_sent(refused.code)
        raise
    handle = CredentialHandle(owner=owner, binding=binding, connection_id=inputs["connection_id"],
                              expected_revision=inputs["connection_revision"], transport=transport,
                              endpoints=endpoints, before_call=renew, row_check=still_granted, dispatch=dispatch)
    intent = ClaimedIntent(job_id, effect_id_for(job_id), inputs["capability_id"], inputs["payload_digest"], payload)
    context = SendContext(binding.connector_id, inputs["capability_id"], handle)
    answer: Any = None
    fault: str | None = None
    interrupted: BaseException | None = None
    try:
        answer = await provider.send(context, intent)
    except ConnectorRefused as refused:
        fault = refused.code
    except Exception:  # noqa: BLE001 - a provider fault; whether it sent is decided below
        fault = "connector_send_failed"
    except BaseException as exc:  # noqa: BLE001 - cancellation still records the outcome first
        fault, interrupted = "connector_send_cancelled", exc
    if not handle.contacted:
        # The request never left: certainly not sent.
        await not_sent(fault or "connector_send_not_contacted")
        if interrupted is not None:
            raise interrupted
        raise ConnectorRefused(fault or "connector_send_not_contacted")
    receipt = _receipt(answer) if fault is None else None
    if receipt is not None and receipt.status == "sent":
        settled = await _settle(job_id, lease_owner, fence, status="succeeded", reason=None, effect_status="succeeded",
                                details={"receipt": "sent"}, provider_ref=receipt.provider_ref)
    elif receipt is not None and receipt.status == "rejected":
        settled = await _settle(job_id, lease_owner, fence, status="failed", reason="connector_send_rejected",
                                effect_status="rejected", details={"receipt": "rejected"},
                                provider_ref=receipt.provider_ref)
    else:
        # The request may have left and the answer does not say what happened: unknown, never re-sent.
        settled = await _settle(job_id, lease_owner, fence, status="unknown_external_effect",
                                reason=fault or "connector_send_in_doubt", effect_status=UNKNOWN,
                                details={"receipt": "in_doubt"},
                                provider_ref=receipt.provider_ref if receipt is not None else None)
    if not settled:
        # Taken over after the contact: the taker settled it (unknown_external_effect), and the readback decides.
        logger.warning("Connector send job %s was taken over after its contact", job_id)
    if interrupted is not None:
        raise interrupted


# ------------------------------------------------------------------ readback

def _checked_readback_key(value: Any) -> str | None:
    if value is None:
        return None
    if not _checked_text(value, MAX_READBACK_KEY):
        raise ConnectorRefused("connector_readback_key_invalid")
    return value


async def readback_send(owner: ConnectorOwner, connector_id: str, job_id: str, *, provider: ConnectorSender,
                        transport: ConnectorTransport, endpoints: OAuthEndpoints,
                        readback_key: str | None = None) -> SendOutcome:
    """Run the send's ``effect_readback`` read once, as new admitted work; resolve the job if it is observed.

    The send runner's own readback uses the fixed request key
    ``send-readback:<job>``, so it runs once. ``readback_key`` (slice 5) is the
    operator's "check again": a fresh, caller-chosen key makes it a new read,
    admitted like any other; the same key replays and never reads twice. It
    only reads: nothing is ever sent again.
    """
    from src.db.engine import get_session
    from src.db.models import WorkflowRunState

    readback_key = _checked_readback_key(readback_key)
    binding = _binding_for(connector_id, provider)
    refusal: str | None = None
    async with get_session() as db:
        run = await _load_run(db, job_id)
        if not _owned_by_principal(run, owner):
            raise ConnectorRefused("connector_send_not_found")
        inputs, cipher = _state(run)
        effect = _send_effect(run, _effects(run))
        pending = (run.status == "unknown_external_effect" and effect is not None
                   and effect.get("status") in {DISPATCHED, UNKNOWN} and not effect.get("reconciled"))
        if pending:
            try:
                payload = await _payload_in(db, owner, await load_row(db, inputs["connection_id"]), job_id, cipher,
                                            inputs)
            except ConnectorRefused as refused:
                pending, refusal = False, refused.code
    if not pending:
        return await _outcome(owner, job_id, replayed=True, readback=refusal)
    if inputs["connector_id"] != connector_id or inputs["manifest_digest"] != binding.digest:
        return await _outcome(owner, job_id, replayed=True, readback="connector_manifest_changed")
    request = ReadRequest(connection_id=inputs["connection_id"], capability_id=inputs["readback_capability_id"],
                          grant_id=inputs["grant_id"], expected_connection_revision=inputs["connection_revision"],
                          expected_grant_revision=inputs["grant_revision"],
                          selectors=inputs["readback_selectors"],
                          request_key=f"send-readback:{job_id}" + (f":{readback_key}" if readback_key else ""))
    probe = EffectProbe(job_id, effect_id_for(job_id), inputs["capability_id"], inputs["payload_digest"], payload,
                        effect.get("provider_ref"))
    read_job_id = read_job_id_for(owner, request)

    async def resolve(db: Any, observed: bool) -> None:
        # Inside the readback's adoption transaction: the answer and the send job commit together.
        current = await _load_run(db, job_id)
        effects = _effects(current) if current is not None else []
        send_effect = _send_effect(current, effects) if current is not None else None
        if current is None or current.lease_owner is not None or send_effect is None:
            raise ConnectorRefused("connector_send_changed")
        # The operator's verdict may have settled the send while this read ran (slice 5): the
        # observation is still kept as a receipt, but it changes nothing about the settled send.
        settled = (current.status != "unknown_external_effect"
                   or send_effect.get("status") not in {DISPATCHED, UNKNOWN} or bool(send_effect.get("reconciled")))
        record_id = f"{job_id}:readback" + (f":{readback_key}" if readback_key else "")
        record = {"effect_id": record_id, "receipt_kind": "readback", "effect_type": "connector_send",
                  "status": "succeeded" if observed else "not_observed",
                  "target_path": send_effect["target_path"], "target_digest": send_effect["target_digest"],
                  "original_effect_id": send_effect["effect_id"],
                  "details": {"verified": observed, "readback_job_id": read_job_id,
                              "readback_observation_only": not observed or settled,
                              "after_settlement": settled}}
        values: dict[str, Any] = {"effect_receipts_json": _canonical([*effects, record])}
        if observed and not settled:
            send_effect.update(status="succeeded", reconciled=True, reconciliation_status="resolved",
                               resolved_by=record_id)
            values.update(status="succeeded", failure_reason=None, finished_at=now(),
                          effect_receipts_json=_canonical([*effects, record]),
                          result_summary="connector send observed by readback")
        if not await _update_run(db, current, [WorkflowRunState.lease_owner.is_(None)], values):
            raise ConnectorRefused("connector_send_changed")

    try:
        outcome = await run_read(owner, connector_id, request, provider=provider, transport=transport,
                                 endpoints=endpoints, effect=probe, effect_adoption=resolve)
    except ConnectorRefused as refused:
        return await _outcome(owner, job_id, replayed=False, readback=refused.code)
    if outcome.replayed:
        return await _outcome(owner, job_id, replayed=True, readback="replayed")
    return await _outcome(owner, job_id, replayed=False,
                          readback="observed" if outcome.effect_observed else "not_observed")


# ------------------------------------------------------------------ operator verdict and projection

async def record_send_verdict(owner: ConnectorOwner, job_id: str, verdict: str, *, expected_revision: int,
                              actor: str = "operator") -> SendOutcome:
    """The operator settles a send whose outcome is unknown: "it was sent" or "it was not sent".

    Only a send in ``unknown_external_effect`` (the request may have left and
    nothing said what happened) takes a verdict. It never sends and never
    reads: it records what the operator checked, in one writer transaction
    with its audit row, at the revision the operator was shown. ``sent`` ends
    the job ``succeeded``; ``not_sent`` ends it ``failed`` with the intent
    ``not_sent``. Either way the send is never tried again.
    """
    from src.db.engine import get_session
    from src.db.models import WorkflowRunState
    from .store import add_audit
    if verdict not in VERDICTS:
        raise ConnectorRefused("connector_send_verdict_invalid")
    if type(expected_revision) is not int or expected_revision < 1:
        raise ConnectorRefused("connector_send_verdict_invalid")
    async with get_session() as db:
        await begin_write(db)
        run = await _load_run(db, job_id)
        if not _owned_by_principal(run, owner):
            raise ConnectorRefused("connector_send_not_found")
        inputs, _cipher = _state(run)
        effects = _effects(run)
        effect = _send_effect(run, effects)
        if (run.status != "unknown_external_effect" or run.lease_owner is not None or effect is None
                or effect.get("status") not in {DISPATCHED, UNKNOWN} or effect.get("reconciled")):
            raise ConnectorRefused("connector_send_not_unknown")
        if run.revision != expected_revision:
            raise ConnectorRefused("connector_send_changed")
        record_id = f"{job_id}:operator-verdict"
        record = {"effect_id": record_id, "receipt_kind": "operator_verdict", "effect_type": "connector_send",
                  "status": "succeeded" if verdict == "sent" else "not_sent",
                  "target_path": effect["target_path"], "target_digest": effect["target_digest"],
                  "original_effect_id": effect["effect_id"],
                  "details": {"verdict": verdict, "decided_by": actor, "provider_contacted": False}}
        effect.update(status="succeeded" if verdict == "sent" else "not_sent", reconciled=True,
                      reconciliation_status="operator_verdict", resolved_by=record_id)
        values: dict[str, Any] = {"effect_receipts_json": _canonical([*effects, record]), "finished_at": now()}
        if verdict == "sent":
            values.update(status="succeeded", failure_reason=None,
                          result_summary="connector send confirmed by the operator")
        else:
            values.update(status="failed", failure_reason="connector_send_operator_not_sent")
        if not await _update_run(db, run, [WorkflowRunState.lease_owner.is_(None)], values):
            raise ConnectorRefused("connector_send_changed")
        add_audit(db, "connector_send_verdict_recorded", f"Connector {inputs['connector_id']}: send outcome set by the operator",
                  {"connector_id": inputs["connector_id"], "connection_id": inputs["connection_id"], "job_id": job_id,
                   "capability_id": inputs["capability_id"], "payload_digest": inputs["payload_digest"],
                   "verdict": verdict, "old_revision": expected_revision}, actor=actor)
    return await _outcome(owner, job_id, replayed=False)


def _late_readback(effects: list[dict[str, Any]]) -> str | None:
    """A readback that finished after the operator settled the send: "observed" or "not_observed"."""
    late = [item for item in effects if item.get("receipt_kind") == "readback"
            and isinstance(item.get("details"), dict) and item["details"].get("after_settlement")]
    if not late:
        return None
    return "observed" if late[-1].get("status") == "succeeded" else "not_observed"


def _project_send(run: Any, approval_status: str | None, owner: ConnectorOwner) -> dict[str, Any]:
    inputs, _cipher = _state(run)
    effects = _effects(run)
    effect = _send_effect(run, effects)
    return {"job_id": run.run_identity, "connector_id": inputs["connector_id"],
            "connection_id": inputs["connection_id"], "capability_id": inputs["capability_id"],
            "approval_id": inputs["approval_id"], "approval_status": approval_status,
            "payload_digest": inputs["payload_digest"], "status": run.status, "revision": run.revision,
            "effect": None if effect is None else effect.get("status"),
            "resolved_by": None if effect is None else effect.get("reconciliation_status"),
            "reason": run.failure_reason, "late_readback": _late_readback(effects),
            # Reading the payload to approve it, approving and sending need the drafting session.
            "drafted_here": run.operator_session_id == owner.session_id}


async def list_sends(owner: ConnectorOwner, connection_id: str) -> list[dict[str, Any]]:
    """The owner's drafts and sends on one connection, without their payloads (``draft_payload`` shows one)."""
    from sqlalchemy import select
    from src.db.engine import get_session
    from src.db.models import ApprovalRequest, WorkflowRunState
    async with get_session() as db:
        runs = (await db.execute(select(WorkflowRunState).where(
            WorkflowRunState.job_kind == JOB_KIND, WorkflowRunState.idempotency_scope == idempotency_scope(connection_id),
            WorkflowRunState.owner_principal_id == owner.principal_id).order_by(
            WorkflowRunState.started_at, WorkflowRunState.run_identity))).scalars().all()
        result = []
        for run in runs:
            if not _owned_by_principal(run, owner):
                continue
            try:
                approval = await db.get(ApprovalRequest, approval_id_for(run.run_identity))
                result.append(_project_send(run, None if approval is None else approval.status, owner))
            except ConnectorRefused:
                continue  # a run whose sealed binding no longer matches is never shown as a send
        return result


async def send_status(owner: ConnectorOwner, job_id: str) -> dict[str, Any]:
    from src.db.engine import get_session
    from src.db.models import ApprovalRequest
    async with get_session() as db:
        run = await _load_run(db, job_id)
        if not _owned_by_principal(run, owner):
            raise ConnectorRefused("connector_send_not_found")
        approval = await db.get(ApprovalRequest, approval_id_for(job_id))
        return _project_send(run, None if approval is None else approval.status, owner)


__all__ = ["APPROVAL_TOOL", "CAPABILITY_VERSION", "ClaimedIntent", "ConnectorSender", "Draft", "DraftContext",
           "DraftOutcome", "DraftRequest", "DraftView", "JOB_KIND", "JOB_LEASE_SECONDS", "SendContext", "SendOutcome",
           "SendReceipt", "approval_fingerprint", "approval_id_for", "cancel_connection_sends_in", "create_draft",
           "discard_draft", "draft_payload", "effect_id_for", "job_id_for", "list_sends", "payload_digest", "readback_send",
           "record_send_verdict", "send_draft", "send_status"]
