"""Offline cryptographic Intel TDX v4 DCAP & NVIDIA NRAS verifier (ADR-042, #1472).

Strict fail-closed primitives built exclusively on Python ``cryptography``:
- Zero network fetches during verification (never queries PCCS, Intel, or NRAS).
- Zero fallback to the ambient OS trust store; every trust anchor must be
  explicitly supplied by the caller.
- Constant-time comparisons for nonces, signer bindings, measurements, and
  anchor digests.
- Unconfigured trust anchors fail closed with
  ``NearAttestationDenied("attestation_trust_anchors_unconfigured")``.
"""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from hashlib import sha256
from hmac import compare_digest
import math
import os
from pathlib import Path
import re
import stat
import struct
from typing import Any, TypeGuard

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.asymmetric.padding import PKCS1v15
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.serialization import Encoding
from cryptography.x509.oid import ExtensionOID

from src.utils.clock import get_clock

from .near_attestation_evidence import VerifiedGatewayReport, VerifiedModelReport
from .near_attestation_policy import (
    NearAttestationDenied,
    TcbVerificationStatus,
    VerifiedGpuVerdict,
    VerifiedTdxReport,
)
from .near_client import strict_json_object


TDX_QUOTE_VERSION = 4
TDX_ATT_KEY_TYPE_ECDSA_P256 = 2
TDX_TEE_TYPE = 0x00000081
TDX_QUOTE_HEADER_SIZE = 48
TDX_QUOTE_BODY_SIZE = 584
TDX_FIXED_BODY_END = TDX_QUOTE_HEADER_SIZE + TDX_QUOTE_BODY_SIZE
TDX_SIG_LEN_SIZE = 4
TDX_ECDSA_SIG_SIZE = 64
TDX_ECDSA_PUBKEY_SIZE = 64
TDX_QE_CERT_DATA_TYPE_QE_REPORT = 6
TDX_CERT_DATA_TYPE_PEM_CHAIN = 5
SGX_REPORT_BODY_SIZE = 384
SGX_REPORT_ATTRIBUTES_OFFSET = 48
SGX_REPORT_DATA_OFFSET = 320
SGX_DEBUG_ATTR_MASK = 0x02
TD_DEBUG_ATTR_MASK = 0x01

MAX_TDX_QUOTE_BYTES = 256 * 1024
MAX_PCK_CHAIN_CERTS = 8
MAX_NRAS_JWT_BYTES = 64 * 1024
MAX_ANCHOR_FILE_BYTES = 1024 * 1024
MIN_RSA_KEY_BITS = 2048

_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_NONCE_BYTES = 32
_BINDING_BYTES = 32
_MEASUREMENT_BYTES = 48
_REPORT_DATA_BYTES = 64
_TEE_TCB_SVN_BYTES = 16
_ZERO_QE_PAD_BYTES = b"\x00" * 32
_MIN_RSA_EXPONENT = 65537
_P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_P384_ORDER = (
    0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFC7634D81F4372DDF581A0DB248B0A77AECEC196ACCC52973
)
_ALLOWED_X509_HASH_TYPES = (hashes.SHA256, hashes.SHA384, hashes.SHA512)
_CURVE_ORDER_BY_COORD_BYTES = {
    32: _P256_ORDER,
    48: _P384_ORDER,
}


class NrasJwtAlgorithm(StrEnum):
    """Strictly allowlisted asymmetric JWS algorithms for NVIDIA NRAS verdicts."""

    ES256 = "ES256"
    ES384 = "ES384"
    RS256 = "RS256"


_ALLOWED_NRAS_ALGS: dict[str, NrasJwtAlgorithm] = {alg.value: alg for alg in NrasJwtAlgorithm}


@dataclass(frozen=True)
class TdxTcbLevelRule:
    """Explicit TCB collateral rule mapping minimum 16-byte ``tee_tcb_svn`` to status."""

    tee_tcb_svn: bytes
    status: TcbVerificationStatus

    def __post_init__(self) -> None:
        if not isinstance(self.tee_tcb_svn, bytes) or len(self.tee_tcb_svn) != _TEE_TCB_SVN_BYTES:
            raise NearAttestationDenied("near_attestation_collateral_invalid")
        if not isinstance(self.status, TcbVerificationStatus):
            raise NearAttestationDenied("near_attestation_collateral_invalid")


@dataclass(frozen=True)
class TdxTcbCollateral:
    """Explicit offline Intel TDX TCB collateral bundle (no network fetch)."""

    tcb_status_rules: tuple[TdxTcbLevelRule, ...] = ()
    revoked_pck_serials: frozenset[int] = frozenset()
    crl_pems: tuple[bytes, ...] = ()
    expires_at_unix: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "tcb_status_rules", tuple(self.tcb_status_rules))
        object.__setattr__(self, "revoked_pck_serials", frozenset(self.revoked_pck_serials))
        object.__setattr__(self, "crl_pems", tuple(self.crl_pems))
        if self.expires_at_unix is not None:
            parsed = _coerce_finite_timestamp(self.expires_at_unix, error_code="near_attestation_collateral_invalid")
            object.__setattr__(self, "expires_at_unix", parsed)


@dataclass(frozen=True)
class ParsedTdxV4Quote:
    """Structurally parsed Intel TDX v4 DCAP quote."""

    header_and_body: bytes
    version: int
    att_key_type: int
    tee_type: int
    tee_tcb_svn: bytes
    mr_seam: bytes
    mr_signer_seam: bytes
    seam_attributes: bytes
    td_attributes: int
    xfam: bytes
    mr_td: bytes
    mr_config_id: bytes
    mr_owner: bytes
    mr_owner_config: bytes
    rtmrs: tuple[bytes, bytes, bytes, bytes]
    report_data: bytes
    quote_signature: bytes
    attestation_key: bytes
    qe_report: bytes
    qe_report_attributes: int
    qe_report_data: bytes
    qe_report_signature: bytes
    qe_auth_data: bytes
    pck_cert_chain_pem: bytes


@dataclass(frozen=True)
class TdxQuoteVerificationResult:
    """Typed verified outcome from ``verify_tdx_v4_quote``."""

    quote: VerifiedTdxReport
    tcb_status: TcbVerificationStatus
    debug_enabled: bool
    tee_tcb_svn: bytes
    mr_seam: bytes
    mr_td: bytes
    mr_config_id: bytes
    rtmrs: tuple[bytes, bytes, bytes, bytes]
    report_data: bytes
    pck_serial_number: int
    attestation_key: bytes


@dataclass(frozen=True)
class NrasTrustedKey:
    """One pinned public signing key from an operator/release-supplied NRAS JWKS."""

    kid: str
    algorithm: NrasJwtAlgorithm
    public_key: ec.EllipticCurvePublicKey | rsa.RSAPublicKey


@dataclass(frozen=True)
class NrasTrustedJwks:
    """Immutable pinned NVIDIA NRAS public key set indexed by ``kid``."""

    keys: Mapping[str, NrasTrustedKey]

    def __post_init__(self) -> None:
        if not isinstance(self.keys, Mapping) or not self.keys:
            raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
        object.__setattr__(self, "keys", dict(self.keys))


@dataclass(frozen=True)
class NrasVerdictVerificationResult:
    """Typed verified outcome from ``verify_nras_verdict``."""

    verdict: VerifiedGpuVerdict
    kid: str
    algorithm: NrasJwtAlgorithm
    issuer: str | None
    expires_at: float
    not_before: float | None
    overall_passed: bool
    nonce: bytes


@dataclass(frozen=True)
class PinnedAttestationVerifiers:
    """Bound async gateway/model verifier callbacks compatible with ``resolve_attested_near_recipient``."""

    verify_gateway: Callable[[bytes, bytes, float], Awaitable[VerifiedGatewayReport]]
    verify_model: Callable[[bytes, bytes, float], Awaitable[VerifiedModelReport]]


def _b64url_decode(segment: str, *, error_code: str) -> bytes:
    if not isinstance(segment, str) or not segment or _B64URL_RE.fullmatch(segment) is None:
        raise NearAttestationDenied(error_code)
    pad_len = (-len(segment)) % 4
    if pad_len == 3:
        raise NearAttestationDenied(error_code)
    try:
        decoded = base64.urlsafe_b64decode((segment + ("=" * pad_len)).encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        raise NearAttestationDenied(error_code) from None
    reencoded = base64.urlsafe_b64encode(decoded).rstrip(b"=").decode("ascii")
    if not compare_digest(reencoded, segment):
        raise NearAttestationDenied(error_code)
    return decoded


def _decode_bytes_field(value: object, *, error_code: str, allow_hex: bool = True) -> bytes:
    if isinstance(value, bytes):
        return value
    if not isinstance(value, str) or not value:
        raise NearAttestationDenied(error_code)
    stripped = value.strip()
    hex_candidate = stripped.removeprefix("0x").removeprefix("0X")
    if allow_hex and len(hex_candidate) % 2 == 0 and _HEX_RE.fullmatch(hex_candidate) is not None:
        return bytes.fromhex(hex_candidate)
    try:
        return base64.b64decode(stripped, validate=True)
    except ValueError:
        raise NearAttestationDenied(error_code) from None


def _decode_fixed_hex(value: object, *, length: int, error_code: str) -> bytes:
    if not isinstance(value, str):
        raise NearAttestationDenied(error_code)
    stripped = value.strip().removeprefix("0x").removeprefix("0X")
    if len(stripped) != length * 2 or _HEX_RE.fullmatch(stripped) is None:
        raise NearAttestationDenied(error_code)
    return bytes.fromhex(stripped)


def _load_p256_public_key_raw(raw_xy: bytes) -> ec.EllipticCurvePublicKey:
    if len(raw_xy) != TDX_ECDSA_PUBKEY_SIZE:
        raise NearAttestationDenied("near_attestation_quote_invalid")
    x_int = int.from_bytes(raw_xy[:32], "big")
    y_int = int.from_bytes(raw_xy[32:], "big")
    try:
        return ec.EllipticCurvePublicNumbers(x_int, y_int, ec.SECP256R1()).public_key()
    except ValueError:
        raise NearAttestationDenied("near_attestation_quote_invalid") from None


def _raw_sig_to_der(raw_sig: bytes, *, coord_bytes: int, error_code: str) -> bytes:
    if len(raw_sig) != coord_bytes * 2:
        raise NearAttestationDenied(error_code)
    order = _CURVE_ORDER_BY_COORD_BYTES.get(coord_bytes)
    if order is None:
        raise NearAttestationDenied(error_code)
    r_int = int.from_bytes(raw_sig[:coord_bytes], "big")
    s_int = int.from_bytes(raw_sig[coord_bytes:], "big")
    if not (1 <= r_int < order and 1 <= s_int < order):
        raise NearAttestationDenied(error_code)
    return encode_dss_signature(r_int, s_int)


def _is_allowed_x509_hash(sig_hash: hashes.HashAlgorithm | None) -> bool:
    return isinstance(sig_hash, _ALLOWED_X509_HASH_TYPES)


def _verify_cert_signature(cert: x509.Certificate, issuer_pub: object) -> None:
    sig_hash = cert.signature_hash_algorithm
    if sig_hash is None or not _is_allowed_x509_hash(sig_hash):
        raise NearAttestationDenied("near_attestation_pck_chain_invalid")
    if isinstance(issuer_pub, ec.EllipticCurvePublicKey):
        issuer_pub.verify(cert.signature, cert.tbs_certificate_bytes, ec.ECDSA(sig_hash))
    elif isinstance(issuer_pub, rsa.RSAPublicKey):
        if issuer_pub.key_size < MIN_RSA_KEY_BITS:
            raise NearAttestationDenied("near_attestation_pck_chain_invalid")
        issuer_pub.verify(cert.signature, cert.tbs_certificate_bytes, PKCS1v15(), sig_hash)
    else:
        raise NearAttestationDenied("near_attestation_pck_chain_invalid")


def _verify_crl_signature(crl: x509.CertificateRevocationList, issuer_pub: object) -> bool:
    sig_hash = crl.signature_hash_algorithm
    if sig_hash is None or not _is_allowed_x509_hash(sig_hash):
        return False
    try:
        if isinstance(issuer_pub, ec.EllipticCurvePublicKey):
            issuer_pub.verify(crl.signature, crl.tbs_certlist_bytes, ec.ECDSA(sig_hash))
            return True
        if isinstance(issuer_pub, rsa.RSAPublicKey) and issuer_pub.key_size >= MIN_RSA_KEY_BITS:
            issuer_pub.verify(crl.signature, crl.tbs_certlist_bytes, PKCS1v15(), sig_hash)
            return True
    except InvalidSignature:
        return False
    return False


def _assert_ca_cert(cert: x509.Certificate, *, intermediates_below: int) -> None:
    try:
        basic = cert.extensions.get_extension_for_oid(ExtensionOID.BASIC_CONSTRAINTS).value
    except x509.ExtensionNotFound:
        raise NearAttestationDenied("near_attestation_pck_chain_invalid") from None
    if not isinstance(basic, x509.BasicConstraints) or basic.ca is not True:
        raise NearAttestationDenied("near_attestation_pck_chain_invalid")
    if basic.path_length is not None and intermediates_below > basic.path_length:
        raise NearAttestationDenied("near_attestation_pck_chain_invalid")
    try:
        key_usage = cert.extensions.get_extension_for_oid(ExtensionOID.KEY_USAGE).value
    except x509.ExtensionNotFound:
        raise NearAttestationDenied("near_attestation_pck_chain_invalid") from None
    if not isinstance(key_usage, x509.KeyUsage) or key_usage.key_cert_sign is not True:
        raise NearAttestationDenied("near_attestation_pck_chain_invalid")


def _assert_leaf_cert(cert: x509.Certificate) -> None:
    try:
        basic = cert.extensions.get_extension_for_oid(ExtensionOID.BASIC_CONSTRAINTS).value
    except x509.ExtensionNotFound:
        basic = None
    if isinstance(basic, x509.BasicConstraints) and basic.ca is True:
        raise NearAttestationDenied("near_attestation_pck_chain_invalid")
    try:
        key_usage = cert.extensions.get_extension_for_oid(ExtensionOID.KEY_USAGE).value
    except x509.ExtensionNotFound:
        return
    if isinstance(key_usage, x509.KeyUsage) and key_usage.digital_signature is not True:
        raise NearAttestationDenied("near_attestation_pck_chain_invalid")


def _assert_crl_issuer_cert(cert: x509.Certificate) -> bool:
    try:
        basic = cert.extensions.get_extension_for_oid(ExtensionOID.BASIC_CONSTRAINTS).value
        key_usage = cert.extensions.get_extension_for_oid(ExtensionOID.KEY_USAGE).value
    except x509.ExtensionNotFound:
        return False
    return (
        isinstance(basic, x509.BasicConstraints)
        and basic.ca is True
        and isinstance(key_usage, x509.KeyUsage)
        and key_usage.crl_sign is True
    )


def _assert_cert_valid_at(cert: x509.Certificate, now_dt: datetime) -> None:
    if now_dt < cert.not_valid_before_utc or now_dt > cert.not_valid_after_utc:
        raise NearAttestationDenied("near_attestation_pck_cert_expired")


def parse_tdx_v4_quote(quote_bytes: bytes) -> ParsedTdxV4Quote:
    """Strictly parse an Intel TDX v4 DCAP quote, rejecting truncation and trailing bytes."""
    if not isinstance(quote_bytes, bytes) or not TDX_FIXED_BODY_END + TDX_SIG_LEN_SIZE <= len(quote_bytes) <= MAX_TDX_QUOTE_BYTES:
        raise NearAttestationDenied("near_attestation_quote_invalid")

    version, att_key_type, tee_type = struct.unpack_from("<HHI", quote_bytes, 0)
    if version != TDX_QUOTE_VERSION:
        raise NearAttestationDenied("near_attestation_quote_version_unsupported")
    if att_key_type != TDX_ATT_KEY_TYPE_ECDSA_P256:
        raise NearAttestationDenied("near_attestation_quote_att_key_unsupported")
    if tee_type != TDX_TEE_TYPE:
        raise NearAttestationDenied("near_attestation_quote_tee_type_unsupported")

    body = quote_bytes[TDX_QUOTE_HEADER_SIZE:TDX_FIXED_BODY_END]
    if len(body) != TDX_QUOTE_BODY_SIZE:
        raise NearAttestationDenied("near_attestation_quote_invalid")

    tee_tcb_svn = body[0:16]
    mr_seam = body[16:64]
    mr_signer_seam = body[64:112]
    seam_attributes = body[112:120]
    td_attributes = struct.unpack_from("<Q", body, 120)[0]
    xfam = body[128:136]
    mr_td = body[136:184]
    mr_config_id = body[184:232]
    mr_owner = body[232:280]
    mr_owner_config = body[280:328]
    rtmrs = (body[328:376], body[376:424], body[424:472], body[472:520])
    report_data = body[520:584]

    sig_data_len = struct.unpack_from("<I", quote_bytes, TDX_FIXED_BODY_END)[0]
    sig_start = TDX_FIXED_BODY_END + TDX_SIG_LEN_SIZE
    sig_end = sig_start + sig_data_len
    if sig_end != len(quote_bytes):
        raise NearAttestationDenied("near_attestation_quote_invalid")
    sig_data = quote_bytes[sig_start:sig_end]

    min_sig_data = TDX_ECDSA_SIG_SIZE + TDX_ECDSA_PUBKEY_SIZE + 6
    if len(sig_data) < min_sig_data:
        raise NearAttestationDenied("near_attestation_quote_invalid")

    quote_signature = sig_data[0:64]
    attestation_key = sig_data[64:128]
    cursor = 128

    qe_cert_data_type, qe_cert_data_size = struct.unpack_from("<HI", sig_data, cursor)
    cursor += 6
    if qe_cert_data_type != TDX_QE_CERT_DATA_TYPE_QE_REPORT or cursor + qe_cert_data_size != len(sig_data):
        raise NearAttestationDenied("near_attestation_quote_invalid")
    qe_section = sig_data[cursor : cursor + qe_cert_data_size]

    qe_fixed_min = SGX_REPORT_BODY_SIZE + TDX_ECDSA_SIG_SIZE + 2
    if len(qe_section) < qe_fixed_min:
        raise NearAttestationDenied("near_attestation_quote_invalid")
    qe_report = qe_section[0:SGX_REPORT_BODY_SIZE]
    qe_report_attributes = struct.unpack_from("<Q", qe_report, SGX_REPORT_ATTRIBUTES_OFFSET)[0]
    qe_report_data = qe_report[SGX_REPORT_DATA_OFFSET:SGX_REPORT_BODY_SIZE]
    qe_report_signature = qe_section[SGX_REPORT_BODY_SIZE : SGX_REPORT_BODY_SIZE + TDX_ECDSA_SIG_SIZE]
    qe_cursor = SGX_REPORT_BODY_SIZE + TDX_ECDSA_SIG_SIZE

    qe_auth_data_len = struct.unpack_from("<H", qe_section, qe_cursor)[0]
    qe_cursor += 2
    if qe_cursor + qe_auth_data_len + 6 > len(qe_section):
        raise NearAttestationDenied("near_attestation_quote_invalid")
    qe_auth_data = qe_section[qe_cursor : qe_cursor + qe_auth_data_len]
    qe_cursor += qe_auth_data_len

    pck_cert_data_type, pck_cert_data_size = struct.unpack_from("<HI", qe_section, qe_cursor)
    qe_cursor += 6
    if pck_cert_data_type != TDX_CERT_DATA_TYPE_PEM_CHAIN or qe_cursor + pck_cert_data_size != len(qe_section):
        raise NearAttestationDenied("near_attestation_quote_invalid")
    pck_cert_chain_pem = qe_section[qe_cursor : qe_cursor + pck_cert_data_size]
    if not pck_cert_chain_pem:
        raise NearAttestationDenied("near_attestation_pck_chain_invalid")

    return ParsedTdxV4Quote(
        header_and_body=quote_bytes[:TDX_FIXED_BODY_END],
        version=version,
        att_key_type=att_key_type,
        tee_type=tee_type,
        tee_tcb_svn=tee_tcb_svn,
        mr_seam=mr_seam,
        mr_signer_seam=mr_signer_seam,
        seam_attributes=seam_attributes,
        td_attributes=td_attributes,
        xfam=xfam,
        mr_td=mr_td,
        mr_config_id=mr_config_id,
        mr_owner=mr_owner,
        mr_owner_config=mr_owner_config,
        rtmrs=rtmrs,
        report_data=report_data,
        quote_signature=quote_signature,
        attestation_key=attestation_key,
        qe_report=qe_report,
        qe_report_attributes=qe_report_attributes,
        qe_report_data=qe_report_data,
        qe_report_signature=qe_report_signature,
        qe_auth_data=qe_auth_data,
        pck_cert_chain_pem=pck_cert_chain_pem,
    )


def _load_trusted_root_cas(trusted_root_ca_pems: Sequence[bytes]) -> list[x509.Certificate]:
    if not trusted_root_ca_pems:
        raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
    roots: list[x509.Certificate] = []
    for pem in trusted_root_ca_pems:
        if not isinstance(pem, bytes) or not pem.strip():
            raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
        try:
            loaded = x509.load_pem_x509_certificates(pem)
        except ValueError:
            raise NearAttestationDenied("attestation_trust_anchors_unconfigured") from None
        if not loaded:
            raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
        for cert in loaded:
            _assert_ca_cert(cert, intermediates_below=0)
            roots.append(cert)
    return roots


def _verify_pck_chain(
    pck_chain_pem: bytes,
    *,
    trusted_roots: Sequence[x509.Certificate],
    now_dt: datetime,
) -> tuple[x509.Certificate, list[x509.Certificate]]:
    try:
        chain = x509.load_pem_x509_certificates(pck_chain_pem)
    except ValueError:
        raise NearAttestationDenied("near_attestation_pck_chain_invalid") from None
    if len(chain) < 2 or len(chain) > MAX_PCK_CHAIN_CERTS:
        raise NearAttestationDenied("near_attestation_pck_chain_invalid")

    for cert in chain:
        _assert_cert_valid_at(cert, now_dt)
    _assert_leaf_cert(chain[0])

    for idx in range(len(chain) - 1):
        child = chain[idx]
        issuer = chain[idx + 1]
        if child.issuer != issuer.subject:
            raise NearAttestationDenied("near_attestation_pck_chain_invalid")
        _assert_ca_cert(issuer, intermediates_below=idx)
        try:
            _verify_cert_signature(child, issuer.public_key())
        except InvalidSignature:
            raise NearAttestationDenied("near_attestation_pck_chain_invalid") from None

    top = chain[-1]
    top_der = top.public_bytes(encoding=Encoding.DER)
    anchor_cert: x509.Certificate | None = None
    for root in trusted_roots:
        root_der = root.public_bytes(encoding=Encoding.DER)
        if compare_digest(top_der, root_der):
            _assert_cert_valid_at(root, now_dt)
            anchor_cert = root
            break

    if anchor_cert is None:
        # Allow a presented chain whose top element is an intermediate signed by a pinned root CA.
        for root in trusted_roots:
            if top.issuer != root.subject:
                continue
            try:
                _assert_cert_valid_at(root, now_dt)
                _assert_ca_cert(root, intermediates_below=len(chain) - 1)
                _verify_cert_signature(top, root.public_key())
            except (InvalidSignature, NearAttestationDenied):
                continue
            anchor_cert = root
            chain = [*chain, root]
            break

    if anchor_cert is None:
        raise NearAttestationDenied("near_attestation_pck_root_untrusted")

    return chain[0], chain


def _check_chain_revoked(
    chain: Sequence[x509.Certificate],
    *,
    collateral: TdxTcbCollateral,
    trusted_roots: Sequence[x509.Certificate],
    now_dt: datetime,
) -> bool:
    for cert in chain:
        if cert.serial_number in collateral.revoked_pck_serials:
            return True
    if not collateral.crl_pems:
        return False
    trusted_issuers = [issuer for issuer in (*chain[1:], *trusted_roots) if _assert_crl_issuer_cert(issuer)]
    for crl_pem in collateral.crl_pems:
        try:
            crl = x509.load_pem_x509_crl(crl_pem)
        except ValueError:
            raise NearAttestationDenied("near_attestation_collateral_invalid") from None
        if crl.next_update_utc is None or crl.last_update_utc is None:
            raise NearAttestationDenied("near_attestation_collateral_invalid")
        if now_dt < crl.last_update_utc or now_dt > crl.next_update_utc:
            raise NearAttestationDenied("near_attestation_collateral_expired")
        verified = any(
            crl.issuer == issuer.subject and _verify_crl_signature(crl, issuer.public_key())
            for issuer in trusted_issuers
        )
        if not verified:
            raise NearAttestationDenied("near_attestation_collateral_invalid")
        # Match serial numbers strictly against the issuing CA's own CRL (never across CAs).
        for cert in chain[:-1]:
            if cert.issuer == crl.issuer and crl.get_revoked_certificate_by_serial_number(cert.serial_number) is not None:
                return True
    return False


_TCB_RULE_PRIORITY: dict[TcbVerificationStatus, int] = {
    TcbVerificationStatus.DEBUG_ENABLED: 5,
    TcbVerificationStatus.REVOKED: 4,
    TcbVerificationStatus.INVALID: 3,
    TcbVerificationStatus.UNVERIFIED: 2,
    TcbVerificationStatus.OUT_OF_DATE: 1,
    TcbVerificationStatus.UP_TO_DATE: 0,
}


def _classify_tcb_status(
    *,
    tee_tcb_svn: bytes,
    debug_enabled: bool,
    revoked: bool,
    collateral: TdxTcbCollateral | None,
    now_unix: float,
) -> TcbVerificationStatus:
    if debug_enabled:
        return TcbVerificationStatus.DEBUG_ENABLED
    if revoked:
        return TcbVerificationStatus.REVOKED
    if collateral is None or not collateral.tcb_status_rules:
        return TcbVerificationStatus.UNVERIFIED
    if collateral.expires_at_unix is not None and now_unix > collateral.expires_at_unix:
        return TcbVerificationStatus.UNVERIFIED
    matched = [
        rule
        for rule in collateral.tcb_status_rules
        if all(actual >= required for actual, required in zip(tee_tcb_svn, rule.tee_tcb_svn, strict=True))
    ]
    if not matched:
        return TcbVerificationStatus.UNVERIFIED
    # Precedence-safe selection independent of rule ordering:
    # severe statuses (DEBUG_ENABLED/REVOKED/INVALID/UNVERIFIED) always dominate;
    # among non-severe tiers, pick the highest-SVN matching rule (ties prefer safer status).
    severe = [rule for rule in matched if _TCB_RULE_PRIORITY.get(rule.status, 3) >= 2]
    if severe:
        return max(severe, key=lambda rule: _TCB_RULE_PRIORITY.get(rule.status, 3)).status
    best = max(matched, key=lambda rule: (rule.tee_tcb_svn, _TCB_RULE_PRIORITY.get(rule.status, 3)))
    return best.status


def verify_tdx_v4_quote(
    quote_bytes: bytes,
    *,
    trusted_root_ca_pems: Sequence[bytes],
    expected_nonce: bytes,
    expected_signing_key: bytes,
    collateral: TdxTcbCollateral | None = None,
    expected_mr_td: bytes | None = None,
    expected_rtmrs: Mapping[int, bytes] | None = None,
    now_unix: float | None = None,
) -> TdxQuoteVerificationResult:
    """Cryptographically verify an Intel TDX v4 DCAP quote offline (zero network)."""
    if not isinstance(expected_nonce, bytes) or len(expected_nonce) != _NONCE_BYTES:
        raise NearAttestationDenied("near_attestation_nonce_invalid")
    if not isinstance(expected_signing_key, bytes) or len(expected_signing_key) != _BINDING_BYTES:
        raise NearAttestationDenied("near_attestation_signer_invalid")
    if expected_mr_td is not None and (not isinstance(expected_mr_td, bytes) or len(expected_mr_td) != _MEASUREMENT_BYTES):
        raise NearAttestationDenied("near_attestation_measurement_invalid")
    if expected_rtmrs is not None:
        for idx, value in expected_rtmrs.items():
            if idx not in (0, 1, 2, 3) or not isinstance(value, bytes) or len(value) != _MEASUREMENT_BYTES:
                raise NearAttestationDenied("near_attestation_measurement_invalid")

    trusted_roots = _load_trusted_root_cas(trusted_root_ca_pems)
    parsed = parse_tdx_v4_quote(quote_bytes)
    checked_unix = _coerce_finite_timestamp(
        get_clock().time() if now_unix is None else now_unix,
        error_code="near_attestation_timestamp_invalid",
    )
    now_dt = datetime.fromtimestamp(checked_unix, tz=timezone.utc)

    pck_leaf, verified_chain = _verify_pck_chain(
        parsed.pck_cert_chain_pem,
        trusted_roots=trusted_roots,
        now_dt=now_dt,
    )
    pck_pub = pck_leaf.public_key()
    if not isinstance(pck_pub, ec.EllipticCurvePublicKey) or not isinstance(pck_pub.curve, ec.SECP256R1):
        raise NearAttestationDenied("near_attestation_pck_chain_invalid")

    # Verify QE report signature under PCK leaf public key.
    qe_sig_der = _raw_sig_to_der(parsed.qe_report_signature, coord_bytes=32, error_code="near_attestation_qe_signature_invalid")
    try:
        pck_pub.verify(qe_sig_der, parsed.qe_report, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        raise NearAttestationDenied("near_attestation_qe_signature_invalid") from None

    # Verify QE report binds SHA256(attestation_key || qe_auth_data) and zero-pads bytes 32..64.
    expected_qe_hash = sha256(parsed.attestation_key + parsed.qe_auth_data).digest()
    if not compare_digest(parsed.qe_report_data[:32], expected_qe_hash):
        raise NearAttestationDenied("near_attestation_qe_report_data_mismatch")
    if not compare_digest(parsed.qe_report_data[32:], _ZERO_QE_PAD_BYTES):
        raise NearAttestationDenied("near_attestation_qe_report_data_mismatch")

    # Verify quote signature over header + body under the ECDSA-P256 attestation key.
    ak_pub = _load_p256_public_key_raw(parsed.attestation_key)
    quote_sig_der = _raw_sig_to_der(parsed.quote_signature, coord_bytes=32, error_code="near_attestation_quote_signature_invalid")
    try:
        ak_pub.verify(quote_sig_der, parsed.header_and_body, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        raise NearAttestationDenied("near_attestation_quote_signature_invalid") from None

    # Verify report_data binds expected signing key (first 32 bytes) and fresh nonce (last 32 bytes).
    if len(parsed.report_data) != _REPORT_DATA_BYTES:
        raise NearAttestationDenied("near_attestation_report_data_invalid")
    if not compare_digest(parsed.report_data[:32], expected_signing_key):
        raise NearAttestationDenied("near_attestation_signer_mismatch")
    if not compare_digest(parsed.report_data[32:], expected_nonce):
        raise NearAttestationDenied("near_attestation_nonce_mismatch")

    # Verify optional measurement pins.
    if expected_mr_td is not None and not compare_digest(parsed.mr_td, expected_mr_td):
        raise NearAttestationDenied("near_attestation_mr_td_mismatch")
    if expected_rtmrs is not None:
        for idx, expected_val in expected_rtmrs.items():
            if not compare_digest(parsed.rtmrs[idx], expected_val):
                raise NearAttestationDenied("near_attestation_rtmr_mismatch")

    debug_enabled = bool(
        (parsed.td_attributes & TD_DEBUG_ATTR_MASK) != 0
        or (parsed.qe_report_attributes & SGX_DEBUG_ATTR_MASK) != 0
    )
    revoked = (
        _check_chain_revoked(
            verified_chain,
            collateral=collateral,
            trusted_roots=trusted_roots,
            now_dt=now_dt,
        )
        if collateral is not None
        else False
    )
    tcb_status = _classify_tcb_status(
        tee_tcb_svn=parsed.tee_tcb_svn,
        debug_enabled=debug_enabled,
        revoked=revoked,
        collateral=collateral,
        now_unix=checked_unix,
    )
    verified_quote = VerifiedTdxReport(
        report_data=parsed.report_data,
        mr_config_id=parsed.mr_config_id,
        tcb_status=tcb_status.value,
        debug_enabled=debug_enabled,
    )
    return TdxQuoteVerificationResult(
        quote=verified_quote,
        tcb_status=tcb_status,
        debug_enabled=debug_enabled,
        tee_tcb_svn=parsed.tee_tcb_svn,
        mr_seam=parsed.mr_seam,
        mr_td=parsed.mr_td,
        mr_config_id=parsed.mr_config_id,
        rtmrs=parsed.rtmrs,
        report_data=parsed.report_data,
        pck_serial_number=pck_leaf.serial_number,
        attestation_key=parsed.attestation_key,
    )


def parse_nras_jwks(jwks_input: NrasTrustedJwks | Mapping[str, object] | bytes) -> NrasTrustedJwks:
    """Parse an explicit pinned NVIDIA NRAS JWKS into typed public keys (zero network)."""
    if isinstance(jwks_input, NrasTrustedJwks):
        return jwks_input
    raw_obj: object
    if isinstance(jwks_input, bytes):
        try:
            raw_obj = strict_json_object(jwks_input)
        except (ValueError, UnicodeError, RecursionError):
            raise NearAttestationDenied("attestation_trust_anchors_unconfigured") from None
    elif isinstance(jwks_input, Mapping):
        raw_obj = dict(jwks_input)
    else:
        raise NearAttestationDenied("attestation_trust_anchors_unconfigured")

    if not isinstance(raw_obj, dict):
        raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
    raw_keys = raw_obj.get("keys")
    if not isinstance(raw_keys, list) or not raw_keys:
        raise NearAttestationDenied("attestation_trust_anchors_unconfigured")

    parsed_keys: dict[str, NrasTrustedKey] = {}
    for entry in raw_keys:
        if not isinstance(entry, dict):
            raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
        kid = entry.get("kid")
        kty = entry.get("kty")
        alg_raw = entry.get("alg")
        use = entry.get("use")
        if not isinstance(kid, str) or not kid.strip() or kid in parsed_keys:
            raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
        if use is not None and use != "sig":
            raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
        if not isinstance(alg_raw, str) or alg_raw not in _ALLOWED_NRAS_ALGS:
            raise NearAttestationDenied("near_attestation_gpu_alg_rejected")
        alg = _ALLOWED_NRAS_ALGS[alg_raw]

        pub_key: ec.EllipticCurvePublicKey | rsa.RSAPublicKey
        if kty == "EC":
            crv = entry.get("crv")
            x_val = entry.get("x")
            y_val = entry.get("y")
            if not isinstance(x_val, str) or not isinstance(y_val, str):
                raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
            x_raw = _b64url_decode(x_val, error_code="attestation_trust_anchors_unconfigured")
            y_raw = _b64url_decode(y_val, error_code="attestation_trust_anchors_unconfigured")
            if alg is NrasJwtAlgorithm.ES256 and crv == "P-256" and len(x_raw) == 32 and len(y_raw) == 32:
                curve: ec.EllipticCurve = ec.SECP256R1()
            elif alg is NrasJwtAlgorithm.ES384 and crv == "P-384" and len(x_raw) == 48 and len(y_raw) == 48:
                curve = ec.SECP384R1()
            else:
                raise NearAttestationDenied("near_attestation_gpu_key_mismatch")
            try:
                pub_key = ec.EllipticCurvePublicNumbers(
                    int.from_bytes(x_raw, "big"),
                    int.from_bytes(y_raw, "big"),
                    curve,
                ).public_key()
            except ValueError:
                raise NearAttestationDenied("attestation_trust_anchors_unconfigured") from None
        elif kty == "RSA" and alg is NrasJwtAlgorithm.RS256:
            n_val = entry.get("n")
            e_val = entry.get("e")
            if not isinstance(n_val, str) or not isinstance(e_val, str):
                raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
            n_raw = _b64url_decode(n_val, error_code="attestation_trust_anchors_unconfigured")
            e_raw = _b64url_decode(e_val, error_code="attestation_trust_anchors_unconfigured")
            exponent = int.from_bytes(e_raw, "big")
            if exponent < _MIN_RSA_EXPONENT or exponent % 2 == 0:
                raise NearAttestationDenied("near_attestation_gpu_key_mismatch")
            try:
                rsa_pub = rsa.RSAPublicNumbers(
                    exponent,
                    int.from_bytes(n_raw, "big"),
                ).public_key()
            except ValueError:
                raise NearAttestationDenied("attestation_trust_anchors_unconfigured") from None
            if rsa_pub.key_size < MIN_RSA_KEY_BITS:
                raise NearAttestationDenied("near_attestation_gpu_key_mismatch")
            pub_key = rsa_pub
        else:
            raise NearAttestationDenied("near_attestation_gpu_key_mismatch")

        parsed_keys[kid] = NrasTrustedKey(kid=kid, algorithm=alg, public_key=pub_key)

    return NrasTrustedJwks(keys=parsed_keys)


def _is_numeric_timestamp(value: object) -> TypeGuard[int | float]:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _coerce_finite_timestamp(value: object, *, error_code: str) -> float:
    if not _is_numeric_timestamp(value):
        raise NearAttestationDenied(error_code)
    try:
        converted = float(value)
    except OverflowError:
        raise NearAttestationDenied(error_code) from None
    if not math.isfinite(converted):
        raise NearAttestationDenied(error_code)
    return converted


def verify_nras_verdict(
    jwt_token: str,
    *,
    trusted_jwks: NrasTrustedJwks | Mapping[str, object] | bytes,
    expected_nonce: bytes,
    now_unix: float | None = None,
    expected_issuer: str | None = None,
    clock_skew_seconds: float = 0.0,
) -> NrasVerdictVerificationResult:
    """Verify a compact JWS/JWT NVIDIA NRAS verdict offline against pinned JWKS."""
    if not isinstance(expected_nonce, bytes) or len(expected_nonce) != _NONCE_BYTES:
        raise NearAttestationDenied("near_attestation_nonce_invalid")
    skew = _coerce_finite_timestamp(clock_skew_seconds, error_code="near_attestation_gpu_invalid")
    if skew < 0:
        raise NearAttestationDenied("near_attestation_gpu_invalid")
    if not isinstance(jwt_token, str) or not 0 < len(jwt_token) <= MAX_NRAS_JWT_BYTES:
        raise NearAttestationDenied("near_attestation_gpu_invalid")

    jwks = parse_nras_jwks(trusted_jwks)
    parts = jwt_token.split(".")
    if len(parts) != 3 or not all(parts):
        raise NearAttestationDenied("near_attestation_gpu_invalid")
    header_b64, payload_b64, sig_b64 = parts

    header_bytes = _b64url_decode(header_b64, error_code="near_attestation_gpu_invalid")
    payload_bytes = _b64url_decode(payload_b64, error_code="near_attestation_gpu_invalid")
    sig_bytes = _b64url_decode(sig_b64, error_code="near_attestation_gpu_invalid")

    try:
        header = strict_json_object(header_bytes)
        payload = strict_json_object(payload_bytes)
    except (ValueError, UnicodeError, RecursionError):
        raise NearAttestationDenied("near_attestation_gpu_invalid") from None
    if not isinstance(header, dict) or not isinstance(payload, dict):
        raise NearAttestationDenied("near_attestation_gpu_invalid")

    if "crit" in header:
        # RFC 7515 §4.1.11: reject any critical header extension we do not implement.
        raise NearAttestationDenied("near_attestation_gpu_header_unsupported")
    raw_alg = header.get("alg")
    raw_kid = header.get("kid")
    if not isinstance(raw_alg, str) or raw_alg not in _ALLOWED_NRAS_ALGS:
        raise NearAttestationDenied("near_attestation_gpu_alg_rejected")
    if not isinstance(raw_kid, str) or not raw_kid.strip():
        raise NearAttestationDenied("near_attestation_gpu_kid_missing")
    alg = _ALLOWED_NRAS_ALGS[raw_alg]
    trusted_key = jwks.keys.get(raw_kid)
    if trusted_key is None:
        raise NearAttestationDenied("near_attestation_gpu_kid_untrusted")
    if trusted_key.algorithm is not alg:
        raise NearAttestationDenied("near_attestation_gpu_alg_rejected")

    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    try:
        if alg is NrasJwtAlgorithm.ES256:
            if not isinstance(trusted_key.public_key, ec.EllipticCurvePublicKey) or not isinstance(
                trusted_key.public_key.curve, ec.SECP256R1
            ):
                raise NearAttestationDenied("near_attestation_gpu_key_mismatch")
            sig_der = _raw_sig_to_der(sig_bytes, coord_bytes=32, error_code="near_attestation_gpu_signature_invalid")
            trusted_key.public_key.verify(sig_der, signing_input, ec.ECDSA(hashes.SHA256()))
        elif alg is NrasJwtAlgorithm.ES384:
            if not isinstance(trusted_key.public_key, ec.EllipticCurvePublicKey) or not isinstance(
                trusted_key.public_key.curve, ec.SECP384R1
            ):
                raise NearAttestationDenied("near_attestation_gpu_key_mismatch")
            sig_der = _raw_sig_to_der(sig_bytes, coord_bytes=48, error_code="near_attestation_gpu_signature_invalid")
            trusted_key.public_key.verify(sig_der, signing_input, ec.ECDSA(hashes.SHA384()))
        elif alg is NrasJwtAlgorithm.RS256:
            if not isinstance(trusted_key.public_key, rsa.RSAPublicKey) or trusted_key.public_key.key_size < MIN_RSA_KEY_BITS:
                raise NearAttestationDenied("near_attestation_gpu_key_mismatch")
            trusted_key.public_key.verify(sig_bytes, signing_input, PKCS1v15(), hashes.SHA256())
    except InvalidSignature:
        raise NearAttestationDenied("near_attestation_gpu_signature_invalid") from None

    checked_unix = _coerce_finite_timestamp(
        get_clock().time() if now_unix is None else now_unix,
        error_code="near_attestation_gpu_claims_invalid",
    )
    exp_float = _coerce_finite_timestamp(payload.get("exp"), error_code="near_attestation_gpu_claims_invalid")
    exp_with_skew = exp_float + skew
    if not math.isfinite(exp_with_skew):
        raise NearAttestationDenied("near_attestation_gpu_claims_invalid")
    if checked_unix >= exp_with_skew:
        raise NearAttestationDenied("near_attestation_gpu_verdict_expired")

    nbf_float: float | None = None
    if "nbf" in payload:
        nbf_float = _coerce_finite_timestamp(payload.get("nbf"), error_code="near_attestation_gpu_claims_invalid")
        now_with_skew = checked_unix + skew
        if not math.isfinite(now_with_skew):
            raise NearAttestationDenied("near_attestation_gpu_claims_invalid")
        if now_with_skew < nbf_float:
            raise NearAttestationDenied("near_attestation_gpu_verdict_not_yet_valid")

    raw_iss = payload.get("iss")
    issuer = raw_iss if isinstance(raw_iss, str) else None
    if expected_issuer is not None and issuer != expected_issuer:
        raise NearAttestationDenied("near_attestation_gpu_issuer_mismatch")

    eat_nonce = payload.get("eat_nonce")
    plain_nonce = payload.get("nonce")
    if eat_nonce is None and plain_nonce is None:
        raise NearAttestationDenied("near_attestation_gpu_nonce_mismatch")
    expected_nonce_hex = expected_nonce.hex()
    verified_nonce_bytes: bytes | None = None
    for candidate in (eat_nonce, plain_nonce):
        if candidate is None:
            continue
        if not isinstance(candidate, str):
            raise NearAttestationDenied("near_attestation_gpu_nonce_mismatch")
        norm = candidate.strip().lower().removeprefix("0x")
        if len(norm) != _NONCE_BYTES * 2 or _HEX_RE.fullmatch(norm) is None:
            raise NearAttestationDenied("near_attestation_gpu_nonce_mismatch")
        if not compare_digest(norm, expected_nonce_hex):
            raise NearAttestationDenied("near_attestation_gpu_nonce_mismatch")
        verified_nonce_bytes = bytes.fromhex(norm)

    if verified_nonce_bytes is None:
        raise NearAttestationDenied("near_attestation_gpu_nonce_mismatch")

    overall_raw = payload.get("x-nvidia-overall-att-result")
    if overall_raw is not True:
        raise NearAttestationDenied("near_attestation_gpu_rejected")

    verdict = VerifiedGpuVerdict(nonce=verified_nonce_bytes, overall_passed=True)
    return NrasVerdictVerificationResult(
        verdict=verdict,
        kid=raw_kid,
        algorithm=alg,
        issuer=issuer,
        expires_at=exp_float,
        not_before=nbf_float,
        overall_passed=True,
        nonce=verified_nonce_bytes,
    )


def _extract_compose_bytes(entry: Mapping[str, object]) -> bytes:
    raw = entry.get("compose")
    if isinstance(raw, str):
        return raw.encode("utf-8")
    raw_event = entry.get("event_log")
    if isinstance(raw_event, str):
        return raw_event.encode("utf-8")
    if isinstance(raw, bytes):
        return raw
    raise NearAttestationDenied("near_attestation_report_invalid")


def _extract_nras_token(entry: Mapping[str, object]) -> str:
    raw = entry.get("nvidia_payload")
    if isinstance(raw, str) and raw.count(".") == 2:
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            decoded = strict_json_object(raw.encode("utf-8"))
        except (ValueError, UnicodeError, RecursionError):
            raise NearAttestationDenied("near_attestation_gpu_invalid") from None
        if isinstance(decoded, dict):
            raw = decoded
    if isinstance(raw, Mapping):
        for key in ("eat_token", "token", "jwt"):
            val = raw.get(key)
            if isinstance(val, str) and val.count(".") == 2:
                return val
    raise NearAttestationDenied("near_attestation_gpu_invalid")


def build_pinned_attestation_verifiers(
    *,
    intel_root_ca_pems: Sequence[bytes] | None = None,
    tdx_collateral: TdxTcbCollateral | None = None,
    nras_jwks: NrasTrustedJwks | Mapping[str, object] | bytes | None = None,
    expected_mr_td: bytes | None = None,
    expected_rtmrs: Mapping[int, bytes] | None = None,
    expected_nras_issuer: str | None = None,
    clock_fn: Callable[[], float] | None = None,
) -> PinnedAttestationVerifiers:
    """Build pinned offline gateway/model verifier callbacks; fail closed when unconfigured."""
    if (
        not intel_root_ca_pems
        or tdx_collateral is None
        or nras_jwks is None
        or not isinstance(expected_nras_issuer, str)
        or not expected_nras_issuer.strip()
    ):
        raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
    pinned_roots = tuple(intel_root_ca_pems)
    _load_trusted_root_cas(pinned_roots)
    parsed_jwks = parse_nras_jwks(nras_jwks)
    now_provider = (lambda: get_clock().time()) if clock_fn is None else clock_fn

    async def verify_gateway(raw: bytes, nonce: bytes, deadline_at: float) -> VerifiedGatewayReport:
        now_unix = _coerce_finite_timestamp(now_provider(), error_code="near_attestation_timestamp_invalid")
        checked_deadline = _coerce_finite_timestamp(deadline_at, error_code="near_attestation_deadline_expired")
        if checked_deadline <= now_unix:
            raise NearAttestationDenied("near_attestation_deadline_expired")
        try:
            decoded = strict_json_object(raw)
        except (ValueError, UnicodeError, RecursionError):
            raise NearAttestationDenied("near_attestation_report_invalid") from None
        if not isinstance(decoded, dict):
            raise NearAttestationDenied("near_attestation_report_invalid")
        gw = decoded.get("gateway_attestation")
        if not isinstance(gw, dict):
            raise NearAttestationDenied("near_attestation_report_invalid")
        quote_bytes = _decode_bytes_field(gw.get("intel_quote"), error_code="near_attestation_quote_invalid")
        signer = _decode_fixed_hex(gw.get("signing_address"), length=32, error_code="near_attestation_signer_invalid")
        raw_spki = gw.get("tls_fingerprint", gw.get("reported_spki"))
        reported_spki = _decode_fixed_hex(raw_spki, length=32, error_code="near_attestation_gateway_peer_mismatch")
        compose = _extract_compose_bytes(gw)
        expected_binding = sha256(signer + reported_spki).digest()
        result = verify_tdx_v4_quote(
            quote_bytes,
            trusted_root_ca_pems=pinned_roots,
            expected_nonce=nonce,
            expected_signing_key=expected_binding,
            collateral=tdx_collateral,
            expected_mr_td=expected_mr_td,
            expected_rtmrs=expected_rtmrs,
            now_unix=now_unix,
        )
        return VerifiedGatewayReport(
            quote=result.quote,
            compose=compose,
            signer=signer,
            reported_spki=reported_spki,
        )

    async def verify_model(raw: bytes, nonce: bytes, deadline_at: float) -> VerifiedModelReport:
        now_unix = _coerce_finite_timestamp(now_provider(), error_code="near_attestation_timestamp_invalid")
        checked_deadline = _coerce_finite_timestamp(deadline_at, error_code="near_attestation_deadline_expired")
        if checked_deadline <= now_unix:
            raise NearAttestationDenied("near_attestation_deadline_expired")
        try:
            decoded = strict_json_object(raw)
        except (ValueError, UnicodeError, RecursionError):
            raise NearAttestationDenied("near_attestation_report_invalid") from None
        if not isinstance(decoded, dict):
            raise NearAttestationDenied("near_attestation_report_invalid")
        entries = decoded.get("all_attestations")
        if isinstance(entries, list) and entries:
            entry = entries[0]
        else:
            entry = decoded
        if not isinstance(entry, dict):
            raise NearAttestationDenied("near_attestation_report_invalid")
        model = entry.get("model")
        if not isinstance(model, str) or not model:
            raise NearAttestationDenied("near_attestation_model_mismatch")
        quote_bytes = _decode_bytes_field(entry.get("intel_quote"), error_code="near_attestation_quote_invalid")
        signer = _decode_fixed_hex(entry.get("signing_address"), length=32, error_code="near_attestation_signer_invalid")
        compose = _extract_compose_bytes(entry)
        nras_token = _extract_nras_token(entry)
        result = verify_tdx_v4_quote(
            quote_bytes,
            trusted_root_ca_pems=pinned_roots,
            expected_nonce=nonce,
            expected_signing_key=signer,
            collateral=tdx_collateral,
            expected_mr_td=expected_mr_td,
            expected_rtmrs=expected_rtmrs,
            now_unix=now_unix,
        )
        gpu_result = verify_nras_verdict(
            nras_token,
            trusted_jwks=parsed_jwks,
            expected_nonce=nonce,
            now_unix=now_unix,
            expected_issuer=expected_nras_issuer,
        )
        return VerifiedModelReport(
            quote=result.quote,
            gpu=gpu_result.verdict,
            compose=compose,
            model=model,
            signer=signer,
            routing_key=signer,
        )

    return PinnedAttestationVerifiers(
        verify_gateway=verify_gateway,
        verify_model=verify_model,
    )


def _read_bounded_anchor_file(raw_path: str | None, *, max_bytes: int = MAX_ANCHOR_FILE_BYTES) -> bytes:
    """Read one operator-configured trust-anchor file via O_NOFOLLOW fd; fail closed."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
    path = Path(raw_path.strip())
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd: int | None = None
    try:
        fd = os.open(path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > max_bytes:
            raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
        chunks: list[bytes] = []
        total = 0
        limit = max_bytes + 1
        while total < limit:
            chunk = os.read(fd, min(65536, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        raw = b"".join(chunks)
    except OSError:
        raise NearAttestationDenied("attestation_trust_anchors_unconfigured") from None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    if not raw or len(raw) > max_bytes:
        raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
    return raw


def _parse_fixed_anchor_hex(raw: object, *, byte_length: int) -> bytes:
    if not isinstance(raw, str):
        raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
    norm = raw.strip().lower().removeprefix("0x")
    if len(norm) != byte_length * 2 or _HEX_RE.fullmatch(norm) is None:
        raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
    return bytes.fromhex(norm)


def parse_tdx_collateral_json(raw: bytes) -> TdxTcbCollateral:
    """Parse an offline Intel TDX TCB collateral JSON bundle; fail closed on malformed data."""
    try:
        decoded = strict_json_object(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise NearAttestationDenied("attestation_trust_anchors_unconfigured") from None
    if not isinstance(decoded, dict):
        raise NearAttestationDenied("attestation_trust_anchors_unconfigured")

    raw_rules = decoded.get("tcb_status_rules")
    if not isinstance(raw_rules, list) or not raw_rules:
        raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
    rules: list[TdxTcbLevelRule] = []
    for entry in raw_rules:
        if not isinstance(entry, dict):
            raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
        svn = _parse_fixed_anchor_hex(entry.get("tee_tcb_svn"), byte_length=_TEE_TCB_SVN_BYTES)
        raw_status = entry.get("status")
        if not isinstance(raw_status, str):
            raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
        try:
            status = TcbVerificationStatus(raw_status)
        except ValueError:
            raise NearAttestationDenied("attestation_trust_anchors_unconfigured") from None
        try:
            rules.append(TdxTcbLevelRule(tee_tcb_svn=svn, status=status))
        except NearAttestationDenied:
            raise NearAttestationDenied("attestation_trust_anchors_unconfigured") from None

    revoked_serials: list[int] = []
    raw_revoked = decoded.get("revoked_pck_serials")
    if raw_revoked is not None:
        if not isinstance(raw_revoked, list):
            raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
        for serial in raw_revoked:
            if not isinstance(serial, int) or isinstance(serial, bool) or serial < 0:
                raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
            revoked_serials.append(serial)

    crl_pems: list[bytes] = []
    raw_crls = decoded.get("crl_pems")
    if raw_crls is not None:
        if not isinstance(raw_crls, list):
            raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
        for pem in raw_crls:
            if not isinstance(pem, str) or not pem.strip():
                raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
            pem_bytes = pem.encode("utf-8")
            try:
                x509.load_pem_x509_crl(pem_bytes)
            except ValueError:
                raise NearAttestationDenied("attestation_trust_anchors_unconfigured") from None
            crl_pems.append(pem_bytes)

    expires_at_unix: float | None = None
    if "expires_at_unix" in decoded and decoded["expires_at_unix"] is not None:
        try:
            expires_at_unix = _coerce_finite_timestamp(
                decoded["expires_at_unix"],
                error_code="attestation_trust_anchors_unconfigured",
            )
        except NearAttestationDenied:
            raise NearAttestationDenied("attestation_trust_anchors_unconfigured") from None

    try:
        return TdxTcbCollateral(
            tcb_status_rules=tuple(rules),
            revoked_pck_serials=frozenset(revoked_serials),
            crl_pems=tuple(crl_pems),
            expires_at_unix=expires_at_unix,
        )
    except NearAttestationDenied:
        raise NearAttestationDenied("attestation_trust_anchors_unconfigured") from None


def _parse_expected_rtmrs_json(raw: bytes) -> dict[int, bytes]:
    try:
        decoded = strict_json_object(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise NearAttestationDenied("attestation_trust_anchors_unconfigured") from None
    if not isinstance(decoded, dict) or not decoded:
        raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
    result: dict[int, bytes] = {}
    for key, value in decoded.items():
        if key not in {"0", "1", "2", "3"}:
            raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
        result[int(key)] = _parse_fixed_anchor_hex(value, byte_length=_MEASUREMENT_BYTES)
    return result


def load_pinned_attestation_verifiers_from_settings(
    cfg: Any | None = None,
    *,
    clock_fn: Callable[[], float] | None = None,
) -> PinnedAttestationVerifiers:
    """Load operator-pinned offline attestation trust anchors from settings.

    Fails closed with ``NearAttestationDenied("attestation_trust_anchors_unconfigured")``
    whenever any required anchor path/issuer is missing, unreadable, empty, oversized,
    or malformed. Performs zero network requests and never falls back to the OS trust store.
    """
    if cfg is None:
        from config.settings import settings as _settings

        cfg = _settings

    intel_root_ca_path = getattr(cfg, "near_attestation_intel_root_ca_path", None)
    tdx_collateral_path = getattr(cfg, "near_attestation_tdx_collateral_path", None)
    nras_jwks_path = getattr(cfg, "near_attestation_nras_jwks_path", None)
    expected_nras_issuer = getattr(cfg, "near_attestation_nras_issuer", None)
    if (
        not isinstance(intel_root_ca_path, str)
        or not intel_root_ca_path.strip()
        or not isinstance(tdx_collateral_path, str)
        or not tdx_collateral_path.strip()
        or not isinstance(nras_jwks_path, str)
        or not nras_jwks_path.strip()
        or not isinstance(expected_nras_issuer, str)
        or not expected_nras_issuer.strip()
    ):
        raise NearAttestationDenied("attestation_trust_anchors_unconfigured")

    root_ca_pem = _read_bounded_anchor_file(intel_root_ca_path)
    collateral_raw = _read_bounded_anchor_file(tdx_collateral_path)
    jwks_raw = _read_bounded_anchor_file(nras_jwks_path)

    collateral = parse_tdx_collateral_json(collateral_raw)

    raw_expected_mr_td = getattr(cfg, "near_attestation_expected_mr_td", None)
    expected_mr_td: bytes | None = None
    if raw_expected_mr_td is not None:
        if not isinstance(raw_expected_mr_td, str) or not raw_expected_mr_td.strip():
            raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
        expected_mr_td = _parse_fixed_anchor_hex(raw_expected_mr_td, byte_length=_MEASUREMENT_BYTES)

    raw_rtmrs_path = getattr(cfg, "near_attestation_expected_rtmrs_path", None)
    expected_rtmrs: dict[int, bytes] | None = None
    if raw_rtmrs_path is not None:
        if not isinstance(raw_rtmrs_path, str) or not raw_rtmrs_path.strip():
            raise NearAttestationDenied("attestation_trust_anchors_unconfigured")
        expected_rtmrs = _parse_expected_rtmrs_json(_read_bounded_anchor_file(raw_rtmrs_path))

    try:
        parsed_jwks = parse_nras_jwks(jwks_raw)
        return build_pinned_attestation_verifiers(
            intel_root_ca_pems=(root_ca_pem,),
            tdx_collateral=collateral,
            nras_jwks=parsed_jwks,
            expected_mr_td=expected_mr_td,
            expected_rtmrs=expected_rtmrs,
            expected_nras_issuer=expected_nras_issuer.strip(),
            clock_fn=clock_fn,
        )
    except NearAttestationDenied:
        raise NearAttestationDenied("attestation_trust_anchors_unconfigured") from None


__all__ = [
    "NrasJwtAlgorithm",
    "NrasTrustedJwks",
    "NrasTrustedKey",
    "NrasVerdictVerificationResult",
    "ParsedTdxV4Quote",
    "PinnedAttestationVerifiers",
    "TDX_ATT_KEY_TYPE_ECDSA_P256",
    "TDX_CERT_DATA_TYPE_PEM_CHAIN",
    "TDX_QE_CERT_DATA_TYPE_QE_REPORT",
    "TDX_QUOTE_BODY_SIZE",
    "TDX_QUOTE_HEADER_SIZE",
    "TDX_QUOTE_VERSION",
    "TDX_TEE_TYPE",
    "TdxQuoteVerificationResult",
    "TdxTcbCollateral",
    "TdxTcbLevelRule",
    "build_pinned_attestation_verifiers",
    "load_pinned_attestation_verifiers_from_settings",
    "parse_nras_jwks",
    "parse_tdx_collateral_json",
    "parse_tdx_v4_quote",
    "verify_nras_verdict",
    "verify_tdx_v4_quote",
]
