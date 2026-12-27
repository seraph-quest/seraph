"""Deterministic offline tests for Batch 2 Track F (#1472, ADR-040 D2).

Covers:
1. Intel TDX v4 DCAP quote parser & cryptographic verifier (synthetic CA chain).
2. NVIDIA NRAS compact JWS/JWT verifier (synthetic ES256 / ES384 / RS256 JWKS).
3. ``build_pinned_attestation_verifiers`` fail-closed default & binding integration.
4. ``httpcore`` compatibility range & structural hook check.
5. Attested SSE ``verification_state`` emission & retraction in ``ws.py`` / ``chat.py``.
6. Per-platform ``platform_binaries`` & offline ``compute_and_verify_pin_entry``.

Zero live/paid/local model inference, zero network calls, zero ambient credentials.
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import struct
from types import SimpleNamespace

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.asymmetric.padding import PKCS1v15
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.x509.oid import NameOID
import pytest

from src.model_fabric import near_attestation_transport
from src.model_fabric.local_model_pack import (
    LOCAL_MODEL_PACK_MANIFESTS,
    LocalModelPackError,
    LocalModelPackErrorCode,
    LocalPackPlatform,
    ManifestPinStatus,
    VerifiedPinEntry,
    compute_and_verify_pin_entry,
    validate_local_asset_url,
)
from src.model_fabric.near_attestation_policy import (
    OUTDATED_TCB_AMBER_DISCLOSURE,
    AttestedNearRecipient,
    NearAttestationDenied,
    StreamVerificationState,
    TcbVerificationStatus,
    check_gateway_binding,
    check_model_binding,
)
from src.model_fabric.near_attestation_verifier import (
    NrasJwtAlgorithm,
    NrasTrustedJwks,
    TDX_ATT_KEY_TYPE_ECDSA_P256,
    TDX_CERT_DATA_TYPE_PEM_CHAIN,
    TDX_QE_CERT_DATA_TYPE_QE_REPORT,
    TDX_QUOTE_HEADER_SIZE,
    TDX_QUOTE_VERSION,
    TDX_TEE_TYPE,
    TdxTcbCollateral,
    TdxTcbLevelRule,
    build_pinned_attestation_verifiers,
    parse_nras_jwks,
    parse_tdx_v4_quote,
    verify_nras_verdict,
    verify_tdx_v4_quote,
)
from src.model_fabric.near_tee import (
    AttestedStreamEvent,
    emit_attested_stream_event,
    reset_attested_stream_event_callback,
    set_attested_stream_event_callback,
)


FIXED_NOW_UNIX = 1_800_000_000.0
FIXED_NOW_DT = datetime.fromtimestamp(FIXED_NOW_UNIX, tz=timezone.utc)
FIXED_NONCE = bytes.fromhex("11" * 32)
FIXED_SIGNER = bytes.fromhex("22" * 32)
FIXED_SPKI = bytes.fromhex("33" * 32)
FIXED_COMPOSE = b'{"compose":"track-f-test"}'
FIXED_MR_CONFIG_ID = b"\x01" + sha256(FIXED_COMPOSE).digest() + b"\x00" * 15
FIXED_MR_TD = bytes.fromhex("44" * 48)
FIXED_RTMRS = (
    bytes.fromhex("51" * 48),
    bytes.fromhex("52" * 48),
    bytes.fromhex("53" * 48),
    bytes.fromhex("54" * 48),
)
FIXED_SVN_UP_TO_DATE = bytes([2, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0])
FIXED_SVN_OUT_OF_DATE = bytes([1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0])


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _der_sig_to_raw(der_sig: bytes, coord_bytes: int) -> bytes:
    r_int, s_int = decode_dss_signature(der_sig)
    return r_int.to_bytes(coord_bytes, "big") + s_int.to_bytes(coord_bytes, "big")


def _pubkey_raw_xy(pub: ec.EllipticCurvePublicKey) -> bytes:
    nums = pub.public_numbers()
    return nums.x.to_bytes(32, "big") + nums.y.to_bytes(32, "big")


def _build_synthetic_pck_chain(
    *,
    pck_expired: bool = False,
    pck_serial: int = 1003,
):
    root_key = ec.generate_private_key(ec.SECP256R1())
    root_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic Intel SGX Root CA")])
    root_cert = (
        x509.CertificateBuilder()
        .subject_name(root_name)
        .issuer_name(root_name)
        .public_key(root_key.public_key())
        .serial_number(1001)
        .not_valid_before(FIXED_NOW_DT - timedelta(days=365))
        .not_valid_after(FIXED_NOW_DT + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=True, path_length=2), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_encipherment=False,
                content_commitment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(root_key, hashes.SHA256())
    )

    inter_key = ec.generate_private_key(ec.SECP256R1())
    inter_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic Intel Platform CA")])
    inter_cert = (
        x509.CertificateBuilder()
        .subject_name(inter_name)
        .issuer_name(root_name)
        .public_key(inter_key.public_key())
        .serial_number(1002)
        .not_valid_before(FIXED_NOW_DT - timedelta(days=180))
        .not_valid_after(FIXED_NOW_DT + timedelta(days=180))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_encipherment=False,
                content_commitment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(root_key, hashes.SHA256())
    )

    pck_key = ec.generate_private_key(ec.SECP256R1())
    pck_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic Intel PCK Leaf")])
    not_after = FIXED_NOW_DT - timedelta(days=1) if pck_expired else FIXED_NOW_DT + timedelta(days=90)
    not_before = FIXED_NOW_DT - timedelta(days=90)
    pck_cert = (
        x509.CertificateBuilder()
        .subject_name(pck_name)
        .issuer_name(inter_name)
        .public_key(pck_key.public_key())
        .serial_number(pck_serial)
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(inter_key, hashes.SHA256())
    )

    root_pem = root_cert.public_bytes(serialization.Encoding.PEM)
    inter_pem = inter_cert.public_bytes(serialization.Encoding.PEM)
    pck_pem = pck_cert.public_bytes(serialization.Encoding.PEM)
    return {
        "root_key": root_key,
        "root_cert": root_cert,
        "root_pem": root_pem,
        "inter_key": inter_key,
        "inter_cert": inter_cert,
        "inter_pem": inter_pem,
        "pck_key": pck_key,
        "pck_cert": pck_cert,
        "pck_pem": pck_pem,
        "chain_pem": pck_pem + inter_pem + root_pem,
    }


def _build_synthetic_crl(
    issuer_key: ec.EllipticCurvePrivateKey,
    issuer_cert: x509.Certificate,
    *,
    revoked_serials: tuple[int, ...] = (),
    expired: bool = False,
) -> bytes:
    builder = (
        x509.CertificateRevocationListBuilder()
        .issuer_name(issuer_cert.subject)
        .last_update(FIXED_NOW_DT - timedelta(days=2))
        .next_update(FIXED_NOW_DT - timedelta(hours=1) if expired else FIXED_NOW_DT + timedelta(days=5))
    )
    for serial in revoked_serials:
        revoked = (
            x509.RevokedCertificateBuilder()
            .serial_number(serial)
            .revocation_date(FIXED_NOW_DT - timedelta(days=1))
            .build()
        )
        builder = builder.add_revoked_certificate(revoked)
    crl = builder.sign(private_key=issuer_key, algorithm=hashes.SHA256())
    return crl.public_bytes(serialization.Encoding.PEM)


def _build_synthetic_tdx_v4_quote(
    chain: dict,
    *,
    signing_key_binding: bytes,
    nonce: bytes = FIXED_NONCE,
    tee_tcb_svn: bytes = FIXED_SVN_UP_TO_DATE,
    td_attributes: int = 0,
    qe_attributes: int = 0,
    mr_td: bytes = FIXED_MR_TD,
    mr_config_id: bytes = FIXED_MR_CONFIG_ID,
    rtmrs: tuple[bytes, bytes, bytes, bytes] = FIXED_RTMRS,
    qe_auth_data: bytes = b"synthetic-qe-auth",
    tamper_quote_body: bool = False,
    tamper_qe_sig: bool = False,
    tamper_qe_auth: bool = False,
    include_root_in_chain: bool = True,
) -> bytes:
    header = struct.pack(
        "<HHIHH16s20s",
        TDX_QUOTE_VERSION,
        TDX_ATT_KEY_TYPE_ECDSA_P256,
        TDX_TEE_TYPE,
        0,
        0,
        b"\xaa" * 16,
        b"\xbb" * 20,
    )
    assert len(header) == TDX_QUOTE_HEADER_SIZE

    report_data = signing_key_binding + nonce
    body = (
        tee_tcb_svn
        + (b"\x10" * 48)  # mr_seam
        + (b"\x11" * 48)  # mr_signer_seam
        + (b"\x00" * 8)  # seam_attributes
        + struct.pack("<Q", td_attributes)
        + (b"\x00" * 8)  # xfam
        + mr_td
        + mr_config_id
        + (b"\x12" * 48)  # mr_owner
        + (b"\x13" * 48)  # mr_owner_config
        + rtmrs[0]
        + rtmrs[1]
        + rtmrs[2]
        + rtmrs[3]
        + report_data
    )
    assert len(body) == 584

    ak_priv = ec.generate_private_key(ec.SECP256R1())
    ak_raw = _pubkey_raw_xy(ak_priv.public_key())
    header_and_body = header + body
    quote_sig_der = ak_priv.sign(header_and_body, ec.ECDSA(hashes.SHA256()))
    quote_sig_raw = _der_sig_to_raw(quote_sig_der, 32)

    qe_report_data = sha256(ak_raw + qe_auth_data).digest() + (b"\x00" * 32)
    qe_report = (
        (b"\x00" * 48)
        + struct.pack("<QQ", qe_attributes, 0)
        + (b"\x00" * 256)
        + qe_report_data
    )
    assert len(qe_report) == 384

    pck_key: ec.EllipticCurvePrivateKey = chain["pck_key"]
    qe_sig_der = pck_key.sign(qe_report, ec.ECDSA(hashes.SHA256()))
    qe_sig_raw = _der_sig_to_raw(qe_sig_der, 32)
    if tamper_qe_sig:
        qe_sig_raw = bytes([qe_sig_raw[0] ^ 0xFF]) + qe_sig_raw[1:]

    presented_auth = qe_auth_data + b"X" if tamper_qe_auth else qe_auth_data
    cert_chain_pem = chain["chain_pem"] if include_root_in_chain else (chain["pck_pem"] + chain["inter_pem"])
    pck_section = struct.pack("<HI", TDX_CERT_DATA_TYPE_PEM_CHAIN, len(cert_chain_pem)) + cert_chain_pem
    qe_payload = qe_report + qe_sig_raw + struct.pack("<H", len(presented_auth)) + presented_auth + pck_section
    qe_section = struct.pack("<HI", TDX_QE_CERT_DATA_TYPE_QE_REPORT, len(qe_payload)) + qe_payload
    sig_data = quote_sig_raw + ak_raw + qe_section

    if tamper_quote_body:
        tampered = bytearray(body)
        tampered[20] ^= 0x01
        body = bytes(tampered)

    return header + body + struct.pack("<I", len(sig_data)) + sig_data


def _make_nras_key_and_jwk(alg: NrasJwtAlgorithm, kid: str):
    if alg is NrasJwtAlgorithm.ES256:
        priv = ec.generate_private_key(ec.SECP256R1())
        nums = priv.public_key().public_numbers()
        jwk = {
            "kty": "EC",
            "kid": kid,
            "use": "sig",
            "alg": "ES256",
            "crv": "P-256",
            "x": _b64url(nums.x.to_bytes(32, "big")),
            "y": _b64url(nums.y.to_bytes(32, "big")),
        }
        return priv, jwk
    if alg is NrasJwtAlgorithm.ES384:
        priv = ec.generate_private_key(ec.SECP384R1())
        nums = priv.public_key().public_numbers()
        jwk = {
            "kty": "EC",
            "kid": kid,
            "use": "sig",
            "alg": "ES384",
            "crv": "P-384",
            "x": _b64url(nums.x.to_bytes(48, "big")),
            "y": _b64url(nums.y.to_bytes(48, "big")),
        }
        return priv, jwk
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    nums = priv.public_key().public_numbers()
    n_bytes = nums.n.to_bytes((nums.n.bit_length() + 7) // 8, "big")
    e_bytes = nums.e.to_bytes((nums.e.bit_length() + 7) // 8, "big")
    jwk = {
        "kty": "RSA",
        "kid": kid,
        "use": "sig",
        "alg": "RS256",
        "n": _b64url(n_bytes),
        "e": _b64url(e_bytes),
    }
    return priv, jwk


def _sign_nras_jwt(
    priv,
    *,
    alg: str,
    kid: str | None,
    payload: dict[str, object],
) -> str:
    header: dict[str, object] = {"typ": "JWT", "alg": alg}
    if kid is not None:
        header["kid"] = kid
    header_b64 = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    if alg == "ES256":
        sig = _der_sig_to_raw(priv.sign(signing_input, ec.ECDSA(hashes.SHA256())), 32)
    elif alg == "ES384":
        sig = _der_sig_to_raw(priv.sign(signing_input, ec.ECDSA(hashes.SHA384())), 48)
    elif alg == "RS256":
        sig = priv.sign(signing_input, PKCS1v15(), hashes.SHA256())
    else:
        sig = b"unsigned"
    return f"{header_b64}.{payload_b64}.{_b64url(sig)}"


def _default_collateral() -> TdxTcbCollateral:
    return TdxTcbCollateral(
        tcb_status_rules=(
            TdxTcbLevelRule(tee_tcb_svn=FIXED_SVN_UP_TO_DATE, status=TcbVerificationStatus.UP_TO_DATE),
            TdxTcbLevelRule(tee_tcb_svn=FIXED_SVN_OUT_OF_DATE, status=TcbVerificationStatus.OUT_OF_DATE),
        ),
    )


# ── 1. Intel TDX v4 DCAP quote verifier ────────────────────────────────────────


def test_tdx_v4_quote_verifies_valid_chain_measurements_and_collateral():
    chain = _build_synthetic_pck_chain()
    quote = _build_synthetic_tdx_v4_quote(chain, signing_key_binding=FIXED_SIGNER)
    result = verify_tdx_v4_quote(
        quote,
        trusted_root_ca_pems=(chain["root_pem"],),
        expected_nonce=FIXED_NONCE,
        expected_signing_key=FIXED_SIGNER,
        collateral=_default_collateral(),
        expected_mr_td=FIXED_MR_TD,
        expected_rtmrs={0: FIXED_RTMRS[0], 3: FIXED_RTMRS[3]},
        now_unix=FIXED_NOW_UNIX,
    )
    assert result.tcb_status is TcbVerificationStatus.UP_TO_DATE
    assert result.debug_enabled is False
    assert result.quote.tcb_status == "UpToDate"
    assert result.mr_td == FIXED_MR_TD
    assert result.rtmrs == FIXED_RTMRS
    assert result.pck_serial_number == 1003

    # Also accepts chain omitting self-signed root when anchored to pinned root CA.
    quote_no_root = _build_synthetic_tdx_v4_quote(
        chain,
        signing_key_binding=FIXED_SIGNER,
        include_root_in_chain=False,
    )
    anchored = verify_tdx_v4_quote(
        quote_no_root,
        trusted_root_ca_pems=(chain["root_pem"],),
        expected_nonce=FIXED_NONCE,
        expected_signing_key=FIXED_SIGNER,
        collateral=_default_collateral(),
        now_unix=FIXED_NOW_UNIX,
    )
    assert anchored.tcb_status is TcbVerificationStatus.UP_TO_DATE


def test_tdx_v4_tcb_classification_and_revocation():
    chain = _build_synthetic_pck_chain()

    # Missing collateral fails closed to UNVERIFIED.
    quote = _build_synthetic_tdx_v4_quote(chain, signing_key_binding=FIXED_SIGNER)
    missing_col = verify_tdx_v4_quote(
        quote,
        trusted_root_ca_pems=(chain["root_pem"],),
        expected_nonce=FIXED_NONCE,
        expected_signing_key=FIXED_SIGNER,
        collateral=None,
        now_unix=FIXED_NOW_UNIX,
    )
    assert missing_col.tcb_status is TcbVerificationStatus.UNVERIFIED
    assert missing_col.quote.tcb_status == "Unverified"

    # Lower SVN classifies strictly as OUT_OF_DATE.
    outdated_quote = _build_synthetic_tdx_v4_quote(
        chain,
        signing_key_binding=FIXED_SIGNER,
        tee_tcb_svn=FIXED_SVN_OUT_OF_DATE,
    )
    outdated_res = verify_tdx_v4_quote(
        outdated_quote,
        trusted_root_ca_pems=(chain["root_pem"],),
        expected_nonce=FIXED_NONCE,
        expected_signing_key=FIXED_SIGNER,
        collateral=_default_collateral(),
        now_unix=FIXED_NOW_UNIX,
    )
    assert outdated_res.tcb_status is TcbVerificationStatus.OUT_OF_DATE

    # Revoked PCK serial via collateral list -> REVOKED.
    revoked_col = TdxTcbCollateral(
        tcb_status_rules=_default_collateral().tcb_status_rules,
        revoked_pck_serials=frozenset({1003}),
    )
    revoked_res = verify_tdx_v4_quote(
        quote,
        trusted_root_ca_pems=(chain["root_pem"],),
        expected_nonce=FIXED_NONCE,
        expected_signing_key=FIXED_SIGNER,
        collateral=revoked_col,
        now_unix=FIXED_NOW_UNIX,
    )
    assert revoked_res.tcb_status is TcbVerificationStatus.REVOKED

    # Revoked PCK serial via signed CRL -> REVOKED; expired CRL -> denied.
    signed_crl = _build_synthetic_crl(chain["inter_key"], chain["inter_cert"], revoked_serials=(1003,))
    crl_res = verify_tdx_v4_quote(
        quote,
        trusted_root_ca_pems=(chain["root_pem"],),
        expected_nonce=FIXED_NONCE,
        expected_signing_key=FIXED_SIGNER,
        collateral=TdxTcbCollateral(
            tcb_status_rules=_default_collateral().tcb_status_rules,
            crl_pems=(signed_crl,),
        ),
        now_unix=FIXED_NOW_UNIX,
    )
    assert crl_res.tcb_status is TcbVerificationStatus.REVOKED

    expired_crl = _build_synthetic_crl(chain["inter_key"], chain["inter_cert"], expired=True)
    with pytest.raises(NearAttestationDenied, match="near_attestation_collateral_expired"):
        verify_tdx_v4_quote(
            quote,
            trusted_root_ca_pems=(chain["root_pem"],),
            expected_nonce=FIXED_NONCE,
            expected_signing_key=FIXED_SIGNER,
            collateral=TdxTcbCollateral(
                tcb_status_rules=_default_collateral().tcb_status_rules,
                crl_pems=(expired_crl,),
            ),
            now_unix=FIXED_NOW_UNIX,
        )

    # Debug TD or QE attribute flags -> DEBUG_ENABLED.
    for td_attr, qe_attr in ((0x01, 0), (0, 0x02)):
        dbg_quote = _build_synthetic_tdx_v4_quote(
            chain,
            signing_key_binding=FIXED_SIGNER,
            td_attributes=td_attr,
            qe_attributes=qe_attr,
        )
        dbg_res = verify_tdx_v4_quote(
            dbg_quote,
            trusted_root_ca_pems=(chain["root_pem"],),
            expected_nonce=FIXED_NONCE,
            expected_signing_key=FIXED_SIGNER,
            collateral=_default_collateral(),
            now_unix=FIXED_NOW_UNIX,
        )
        assert dbg_res.debug_enabled is True
        assert dbg_res.tcb_status is TcbVerificationStatus.DEBUG_ENABLED


def test_tdx_v4_quote_rejects_untrusted_root_tampering_and_binding_mismatches():
    chain = _build_synthetic_pck_chain()
    other_chain = _build_synthetic_pck_chain()
    expired_chain = _build_synthetic_pck_chain(pck_expired=True)
    valid_quote = _build_synthetic_tdx_v4_quote(chain, signing_key_binding=FIXED_SIGNER)

    with pytest.raises(NearAttestationDenied, match="attestation_trust_anchors_unconfigured"):
        verify_tdx_v4_quote(
            valid_quote,
            trusted_root_ca_pems=(),
            expected_nonce=FIXED_NONCE,
            expected_signing_key=FIXED_SIGNER,
            now_unix=FIXED_NOW_UNIX,
        )

    with pytest.raises(NearAttestationDenied, match="near_attestation_pck_root_untrusted"):
        verify_tdx_v4_quote(
            valid_quote,
            trusted_root_ca_pems=(other_chain["root_pem"],),
            expected_nonce=FIXED_NONCE,
            expected_signing_key=FIXED_SIGNER,
            collateral=_default_collateral(),
            now_unix=FIXED_NOW_UNIX,
        )

    expired_quote = _build_synthetic_tdx_v4_quote(expired_chain, signing_key_binding=FIXED_SIGNER)
    with pytest.raises(NearAttestationDenied, match="near_attestation_pck_cert_expired"):
        verify_tdx_v4_quote(
            expired_quote,
            trusted_root_ca_pems=(expired_chain["root_pem"],),
            expected_nonce=FIXED_NONCE,
            expected_signing_key=FIXED_SIGNER,
            collateral=_default_collateral(),
            now_unix=FIXED_NOW_UNIX,
        )

    for kwargs, expected_code in (
        ({"tamper_quote_body": True}, "near_attestation_quote_signature_invalid"),
        ({"tamper_qe_sig": True}, "near_attestation_qe_signature_invalid"),
        ({"tamper_qe_auth": True}, "near_attestation_qe_report_data_mismatch"),
    ):
        bad_q = _build_synthetic_tdx_v4_quote(chain, signing_key_binding=FIXED_SIGNER, **kwargs)
        with pytest.raises(NearAttestationDenied, match=expected_code):
            verify_tdx_v4_quote(
                bad_q,
                trusted_root_ca_pems=(chain["root_pem"],),
                expected_nonce=FIXED_NONCE,
                expected_signing_key=FIXED_SIGNER,
                collateral=_default_collateral(),
                now_unix=FIXED_NOW_UNIX,
            )

    for verify_kwargs, expected_code in (
        ({"expected_nonce": b"\x99" * 32}, "near_attestation_nonce_mismatch"),
        ({"expected_signing_key": b"\x88" * 32}, "near_attestation_signer_mismatch"),
        ({"expected_mr_td": b"\x77" * 48}, "near_attestation_mr_td_mismatch"),
        ({"expected_rtmrs": {2: b"\x66" * 48}}, "near_attestation_rtmr_mismatch"),
    ):
        params = {
            "trusted_root_ca_pems": (chain["root_pem"],),
            "expected_nonce": FIXED_NONCE,
            "expected_signing_key": FIXED_SIGNER,
            "collateral": _default_collateral(),
            "now_unix": FIXED_NOW_UNIX,
            **verify_kwargs,
        }
        with pytest.raises(NearAttestationDenied, match=expected_code):
            verify_tdx_v4_quote(valid_quote, **params)

    # Trailing byte rejected.
    with pytest.raises(NearAttestationDenied, match="near_attestation_quote_invalid"):
        parse_tdx_v4_quote(valid_quote + b"\x00")


# ── 2. NVIDIA NRAS compact JWS/JWT verifier ───────────────────────────────────


@pytest.mark.parametrize("alg", [NrasJwtAlgorithm.ES256, NrasJwtAlgorithm.ES384, NrasJwtAlgorithm.RS256])
def test_nras_verdict_accepts_allowlisted_algorithms(alg: NrasJwtAlgorithm):
    kid = f"nras-{alg.value.lower()}"
    priv, jwk = _make_nras_key_and_jwk(alg, kid)
    token = _sign_nras_jwt(
        priv,
        alg=alg.value,
        kid=kid,
        payload={
            "iss": "https://nras.attestation.nvidia.com",
            "exp": int(FIXED_NOW_UNIX) + 300,
            "nbf": int(FIXED_NOW_UNIX) - 60,
            "eat_nonce": FIXED_NONCE.hex(),
            "x-nvidia-overall-att-result": True,
        },
    )
    res = verify_nras_verdict(
        token,
        trusted_jwks={"keys": [jwk]},
        expected_nonce=FIXED_NONCE,
        now_unix=FIXED_NOW_UNIX,
        expected_issuer="https://nras.attestation.nvidia.com",
    )
    assert res.overall_passed is True
    assert res.algorithm is alg
    assert res.kid == kid
    assert res.verdict.nonce == FIXED_NONCE
    assert res.verdict.overall_passed is True


def test_nras_verdict_rejects_disallowed_algs_bad_claims_and_tampering():
    priv, jwk = _make_nras_key_and_jwk(NrasJwtAlgorithm.ES256, "k1")
    jwks = parse_nras_jwks({"keys": [jwk]})
    assert isinstance(jwks, NrasTrustedJwks)

    valid_payload: dict[str, object] = {
        "iss": "https://nras.attestation.nvidia.com",
        "exp": int(FIXED_NOW_UNIX) + 120,
        "eat_nonce": FIXED_NONCE.hex(),
        "x-nvidia-overall-att-result": True,
    }

    for bad_alg, bad_kid, code in (
        ("none", "k1", "near_attestation_gpu_alg_rejected"),
        ("HS256", "k1", "near_attestation_gpu_alg_rejected"),
        ("ES384", "k1", "near_attestation_gpu_alg_rejected"),
        ("ES256", None, "near_attestation_gpu_kid_missing"),
        ("ES256", "unknown", "near_attestation_gpu_kid_untrusted"),
    ):
        tok = _sign_nras_jwt(priv, alg=bad_alg, kid=bad_kid, payload=valid_payload)
        with pytest.raises(NearAttestationDenied, match=code):
            verify_nras_verdict(tok, trusted_jwks=jwks, expected_nonce=FIXED_NONCE, now_unix=FIXED_NOW_UNIX)

    for payload_patch, code in (
        ({"exp": int(FIXED_NOW_UNIX) - 1}, "near_attestation_gpu_verdict_expired"),
        ({"nbf": int(FIXED_NOW_UNIX) + 10}, "near_attestation_gpu_verdict_not_yet_valid"),
        ({"eat_nonce": "aa" * 32}, "near_attestation_gpu_nonce_mismatch"),
        ({"x-nvidia-overall-att-result": False}, "near_attestation_gpu_rejected"),
        ({"x-nvidia-overall-att-result": "true"}, "near_attestation_gpu_rejected"),
        ({"x-nvidia-overall-att-result": 1}, "near_attestation_gpu_rejected"),
        ({"exp": True}, "near_attestation_gpu_claims_invalid"),
    ):
        tok = _sign_nras_jwt(priv, alg="ES256", kid="k1", payload={**valid_payload, **payload_patch})
        with pytest.raises(NearAttestationDenied, match=code):
            verify_nras_verdict(tok, trusted_jwks=jwks, expected_nonce=FIXED_NONCE, now_unix=FIXED_NOW_UNIX)

    # Issuer mismatch fails closed.
    tok_valid = _sign_nras_jwt(priv, alg="ES256", kid="k1", payload=valid_payload)
    with pytest.raises(NearAttestationDenied, match="near_attestation_gpu_issuer_mismatch"):
        verify_nras_verdict(
            tok_valid,
            trusted_jwks=jwks,
            expected_nonce=FIXED_NONCE,
            now_unix=FIXED_NOW_UNIX,
            expected_issuer="https://other.issuer.invalid",
        )

    # Tampered signature fails closed.
    p_hdr, p_body, p_sig = tok_valid.split(".")
    bad_sig_tok = f"{p_hdr}.{p_body}.{'A' if p_sig[0] != 'A' else 'B'}{p_sig[1:]}"
    with pytest.raises(NearAttestationDenied, match="near_attestation_gpu_signature_invalid"):
        verify_nras_verdict(bad_sig_tok, trusted_jwks=jwks, expected_nonce=FIXED_NONCE, now_unix=FIXED_NOW_UNIX)


# ── 3. Production factory & policy binding integration ────────────────────────


@pytest.mark.asyncio
async def test_build_pinned_attestation_verifiers_fails_closed_and_binds_reports():
    chain = _build_synthetic_pck_chain()
    priv, jwk = _make_nras_key_and_jwk(NrasJwtAlgorithm.ES256, "nras-prod-1")

    with pytest.raises(NearAttestationDenied, match="attestation_trust_anchors_unconfigured"):
        build_pinned_attestation_verifiers()
    with pytest.raises(NearAttestationDenied, match="attestation_trust_anchors_unconfigured"):
        build_pinned_attestation_verifiers(intel_root_ca_pems=(chain["root_pem"],), tdx_collateral=_default_collateral())
    with pytest.raises(NearAttestationDenied, match="attestation_trust_anchors_unconfigured"):
        build_pinned_attestation_verifiers(intel_root_ca_pems=(chain["root_pem"],), nras_jwks={"keys": [jwk]})

    verifiers = build_pinned_attestation_verifiers(
        intel_root_ca_pems=(chain["root_pem"],),
        tdx_collateral=_default_collateral(),
        nras_jwks={"keys": [jwk]},
        expected_mr_td=FIXED_MR_TD,
        expected_nras_issuer="https://nras.attestation.nvidia.com",
        clock_fn=lambda: FIXED_NOW_UNIX,
    )

    with pytest.raises(NearAttestationDenied, match="attestation_trust_anchors_unconfigured"):
        build_pinned_attestation_verifiers(
            intel_root_ca_pems=(chain["root_pem"],),
            tdx_collateral=_default_collateral(),
            nras_jwks={"keys": [jwk]},
        )

    gw_quote = _build_synthetic_tdx_v4_quote(
        chain,
        signing_key_binding=sha256(FIXED_SIGNER + FIXED_SPKI).digest(),
    )
    gw_raw = json.dumps(
        {
            "gateway_attestation": {
                "intel_quote": base64.b64encode(gw_quote).decode("ascii"),
                "signing_address": FIXED_SIGNER.hex(),
                "tls_fingerprint": FIXED_SPKI.hex(),
                "compose": FIXED_COMPOSE.decode("utf-8"),
            }
        }
    ).encode("utf-8")
    gw_report = await verifiers.verify_gateway(gw_raw, FIXED_NONCE, FIXED_NOW_UNIX + 30)
    gw_eval = check_gateway_binding(
        gw_report.quote,
        nonce=FIXED_NONCE,
        compose=gw_report.compose,
        signer=gw_report.signer,
        observed_spki=FIXED_SPKI,
        reported_spki=gw_report.reported_spki,
    )
    assert gw_eval.tcb_status is TcbVerificationStatus.UP_TO_DATE
    assert gw_eval.tee_verified is True

    model_quote = _build_synthetic_tdx_v4_quote(chain, signing_key_binding=FIXED_SIGNER)
    nras_jwt = _sign_nras_jwt(
        priv,
        alg="ES256",
        kid="nras-prod-1",
        payload={
            "iss": "https://nras.attestation.nvidia.com",
            "exp": int(FIXED_NOW_UNIX) + 60,
            "eat_nonce": FIXED_NONCE.hex(),
            "x-nvidia-overall-att-result": True,
        },
    )
    model_raw = json.dumps(
        {
            "all_attestations": [
                {
                    "model": "Qwen/Qwen3-30B-A3B",
                    "intel_quote": model_quote.hex(),
                    "nvidia_payload": {"eat_token": nras_jwt},
                    "signing_address": FIXED_SIGNER.hex(),
                    "compose": FIXED_COMPOSE.decode("utf-8"),
                }
            ]
        }
    ).encode("utf-8")
    model_report = await verifiers.verify_model(model_raw, FIXED_NONCE, FIXED_NOW_UNIX + 30)
    model_eval = check_model_binding(
        model_report.quote,
        model_report.gpu,
        nonce=FIXED_NONCE,
        compose=model_report.compose,
        expected_model="Qwen/Qwen3-30B-A3B",
        reported_model=model_report.model,
        signer=model_report.signer,
        routing_key=model_report.routing_key,
        layout="signer",
    )
    assert model_eval.tcb_status is TcbVerificationStatus.UP_TO_DATE

    with pytest.raises(NearAttestationDenied, match="near_attestation_deadline_expired"):
        await verifiers.verify_gateway(gw_raw, FIXED_NONCE, FIXED_NOW_UNIX - 1)


# ── 4. Relaxed httpcore range & structural runtime hook check ─────────────────


def test_httpcore_compatibility_range_and_structural_hook_check(monkeypatch):
    # Installed version (1.0.9) passes.
    near_attestation_transport.require_attestation_transport_version()

    # Another 1.0.x patch passes when structural hooks exist.
    monkeypatch.setattr(near_attestation_transport, "version", lambda _name: "1.0.12")
    near_attestation_transport.require_attestation_transport_version()

    for bad_ver in ("1.0.8", "1.0.9rc1", "1.0.9.dev1", "1.1.0", "2.0.0", "not-a-version"):
        monkeypatch.setattr(near_attestation_transport, "version", lambda _name, v=bad_ver: v)
        with pytest.raises(NearAttestationDenied, match="near_attestation_transport_incompatible"):
            near_attestation_transport.require_attestation_transport_version()

    # Unreadable source fails closed.
    monkeypatch.setattr(near_attestation_transport, "version", lambda _name: "1.0.9")

    def _raise_oserror(_obj):
        raise OSError("source stripped")

    monkeypatch.setattr(near_attestation_transport.inspect, "getsource", _raise_oserror)
    with pytest.raises(NearAttestationDenied, match="near_attestation_transport_incompatible"):
        near_attestation_transport.require_attestation_transport_version()
    monkeypatch.undo()

    # Missing structural hook fails closed even inside allowed version range.
    monkeypatch.setattr(near_attestation_transport, "version", lambda _name: "1.0.9")
    monkeypatch.setattr(
        near_attestation_transport,
        "httpcore",
        SimpleNamespace(_trace=SimpleNamespace(Trace=SimpleNamespace())),
    )
    with pytest.raises(NearAttestationDenied, match="near_attestation_transport_incompatible"):
        near_attestation_transport.require_attestation_transport_version()


# ── 5. Attested SSE verification_state wire projection & callback seam ────────


def test_attested_stream_event_wire_projection_and_callback_seam():
    from src.api.ws import _dump_ws_response
    from src.models.schemas import WSResponse

    unattested_frame = _dump_ws_response(WSResponse(type="delta", content="hi", session_id="s1"))
    assert "verification_state" not in json.loads(unattested_frame)

    captured: list[AttestedStreamEvent] = []
    token = set_attested_stream_event_callback(captured.append)
    try:
        ev_stream = AttestedStreamEvent(
            verification_state=StreamVerificationState.UNVERIFIED_STREAM,
            delta="hello",
            tcb_status=TcbVerificationStatus.OUT_OF_DATE,
            amber_disclosure=OUTDATED_TCB_AMBER_DISCLOSURE,
        )
        ev_ok = AttestedStreamEvent(
            verification_state=StreamVerificationState.RECEIPT_VERIFIED,
            is_terminal=True,
            durable_output_adopted=True,
            tcb_status=TcbVerificationStatus.UP_TO_DATE,
            tee_verified=True,
            verified_text="hello",
            completion_id="chatcmpl-1",
        )
        ev_fail = AttestedStreamEvent(
            verification_state=StreamVerificationState.RECEIPT_FAILED,
            is_terminal=True,
            retract_stream=True,
            reason_code="near_attestation_signature_invalid",
        )
        for ev in (ev_stream, ev_ok, ev_fail):
            emit_attested_stream_event(ev)
    finally:
        reset_attested_stream_event_callback(token)

    assert [ev.verification_state for ev in captured] == [
        StreamVerificationState.UNVERIFIED_STREAM,
        StreamVerificationState.RECEIPT_VERIFIED,
        StreamVerificationState.RECEIPT_FAILED,
    ]

    delta_payload = json.loads(
        _dump_ws_response(WSResponse(type="delta", content="hello", session_id="s1"), attestation_event=ev_stream)
    )
    assert delta_payload["verification_state"] == "unverified_stream"
    assert delta_payload["retract_stream"] is False
    assert delta_payload["tee_verified"] is False
    assert delta_payload["amber_disclosure"] == OUTDATED_TCB_AMBER_DISCLOSURE

    final_payload = json.loads(
        _dump_ws_response(WSResponse(type="final", content="hello", session_id="s1"), attestation_event=ev_ok)
    )
    assert final_payload["verification_state"] == "receipt_verified"
    assert final_payload["retract_stream"] is False
    assert final_payload["tee_verified"] is True
    assert final_payload["completion_id"] == "chatcmpl-1"

    fail_payload = json.loads(
        _dump_ws_response(WSResponse(type="error", content="retracted", session_id="s1"), attestation_event=ev_fail)
    )
    assert fail_payload["verification_state"] == "receipt_failed"
    assert fail_payload["retract_stream"] is True
    assert fail_payload["reason_code"] == "near_attestation_signature_invalid"


# ── 6. Per-platform platform_binaries & offline compute_and_verify_pin_entry ──


def test_default_llama_pack_has_unpinned_platform_binaries_and_offline_pin_helper(
    tmp_path: Path, monkeypatch
):
    spec = LOCAL_MODEL_PACK_MANIFESTS["llama-qwen2.5-3b-q4"]
    assert spec.pin_status is ManifestPinStatus.PENDING_REVIEW
    assert spec.binary_sha256 is None
    assert spec.model_sha256 is None

    expected_platforms = {
        LocalPackPlatform.DARWIN_ARM64,
        LocalPackPlatform.LINUX_X86_64,
        LocalPackPlatform.LINUX_ARM64,
    }
    assert set(spec.platform_binaries.keys()) == expected_platforms
    for plat, artifact in spec.platform_binaries.items():
        assert validate_local_asset_url(artifact.url) == artifact.url
        assert artifact.sha256 is None, f"Unpinned platform {plat.value} must never carry a fake digest"
        assert artifact.max_bytes > 0

    monkeypatch.chdir(tmp_path)
    bin_bytes = b"#!/bin/sh\necho synthetic-llama-server\n"
    model_bytes = b"GGUF\x03\x00\x00\x00synthetic-weights"
    bin_file = Path("llama-server")
    model_file = Path("model.gguf")
    bin_file.write_bytes(bin_bytes)
    model_file.write_bytes(model_bytes)
    expected_bin = sha256(bin_bytes).hexdigest()
    expected_model = sha256(model_bytes).hexdigest()

    # Discovery mode (no expected digests): PENDING_REVIEW, verified=False.
    discovered = compute_and_verify_pin_entry(bin_file, model_file)
    assert isinstance(discovered, VerifiedPinEntry)
    assert discovered.binary_sha256 == expected_bin
    assert discovered.binary_size_bytes == len(bin_bytes)
    assert discovered.model_sha256 == expected_model
    assert discovered.model_size_bytes == len(model_bytes)
    assert discovered.verified is False
    assert discovered.pin_status is ManifestPinStatus.PENDING_REVIEW

    # Matching expected digests -> PINNED, verified=True.
    pinned = compute_and_verify_pin_entry(
        bin_file,
        model_file,
        expected_binary_sha256=expected_bin,
        expected_model_sha256=expected_model,
    )
    assert pinned.verified is True
    assert pinned.pin_status is ManifestPinStatus.PINNED

    # Mismatch fails closed.
    with pytest.raises(LocalModelPackError) as bad_bin:
        compute_and_verify_pin_entry(bin_file, model_file, expected_binary_sha256="0" * 64)
    assert bad_bin.value.code is LocalModelPackErrorCode.SHA256_MISMATCH

    with pytest.raises(LocalModelPackError) as bad_model:
        compute_and_verify_pin_entry(bin_file, model_file, expected_model_sha256="f" * 64)
    assert bad_model.value.code is LocalModelPackErrorCode.SHA256_MISMATCH

    # Symlink artifact & symlink parent dir fail closed with SYMLINK_REJECTED.
    symlink_bin = Path("llama-link")
    symlink_bin.symlink_to(bin_file)
    with pytest.raises(LocalModelPackError) as sym_exc:
        compute_and_verify_pin_entry(symlink_bin, model_file)
    assert sym_exc.value.code is LocalModelPackErrorCode.SYMLINK_REJECTED

    symlink_dir = Path("dir-link")
    real_dir = Path("real-dir")
    real_dir.mkdir()
    (real_dir / "llama-server").write_bytes(bin_bytes)
    symlink_dir.symlink_to(real_dir)
    with pytest.raises(LocalModelPackError) as sym_dir_exc:
        compute_and_verify_pin_entry(symlink_dir / "llama-server", model_file)
    assert sym_dir_exc.value.code is LocalModelPackErrorCode.SYMLINK_REJECTED

    # Ancestor symlink (grandparent) also fails closed via dir_fd walk.
    nested_real = real_dir / "nested"
    nested_real.mkdir()
    (nested_real / "llama-server").write_bytes(bin_bytes)
    with pytest.raises(LocalModelPackError) as anc_exc:
        compute_and_verify_pin_entry(symlink_dir / "nested" / "llama-server", model_file)
    assert anc_exc.value.code is LocalModelPackErrorCode.SYMLINK_REJECTED

    # Non-regular file (FIFO) fails closed without blocking thanks to O_NONBLOCK.
    fifo_path = Path("named-pipe")
    os.mkfifo(fifo_path)
    with pytest.raises(LocalModelPackError) as fifo_exc:
        compute_and_verify_pin_entry(fifo_path, model_file)
    assert fifo_exc.value.code is LocalModelPackErrorCode.NOT_REGULAR_FILE


# ── 7. Security-review regression tests (#1472) ───────────────────────────────


def test_review_regressions_x509_crl_collateral_and_qe_padding():
    chain = _build_synthetic_pck_chain()
    valid_quote = _build_synthetic_tdx_v4_quote(chain, signing_key_binding=FIXED_SIGNER)

    # 1. CRL issuer mismatch: root CRL listing PCK leaf serial MUST NOT match cert issued by intermediate.
    root_crl_with_leaf_serial = _build_synthetic_crl(
        chain["root_key"], chain["root_cert"], revoked_serials=(chain["pck_cert"].serial_number,)
    )
    res_mismatch = verify_tdx_v4_quote(
        valid_quote,
        trusted_root_ca_pems=(chain["root_pem"],),
        expected_nonce=FIXED_NONCE,
        expected_signing_key=FIXED_SIGNER,
        collateral=TdxTcbCollateral(
            tcb_status_rules=_default_collateral().tcb_status_rules,
            crl_pems=(root_crl_with_leaf_serial,),
        ),
        now_unix=FIXED_NOW_UNIX,
    )
    assert res_mismatch.tcb_status is TcbVerificationStatus.UP_TO_DATE

    # 2. Missing CRL next_update fails closed.
    from src.model_fabric import near_attestation_verifier as verifier_mod

    class _NoNextUpdateCrl:
        next_update_utc = None
        last_update_utc = FIXED_NOW_DT - timedelta(days=1)

    real_load_crl = verifier_mod.x509.load_pem_x509_crl
    signed_crl = _build_synthetic_crl(chain["inter_key"], chain["inter_cert"])
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(verifier_mod.x509, "load_pem_x509_crl", lambda _pem: _NoNextUpdateCrl())
        with pytest.raises(NearAttestationDenied, match="near_attestation_collateral_invalid"):
            verify_tdx_v4_quote(
                valid_quote,
                trusted_root_ca_pems=(chain["root_pem"],),
                expected_nonce=FIXED_NONCE,
                expected_signing_key=FIXED_SIGNER,
                collateral=TdxTcbCollateral(
                    tcb_status_rules=_default_collateral().tcb_status_rules,
                    crl_pems=(signed_crl,),
                ),
                now_unix=FIXED_NOW_UNIX,
            )
    assert real_load_crl is verifier_mod.x509.load_pem_x509_crl

    # 3. CA missing crl_sign rejected as CRL issuer.
    no_crl_key = ec.generate_private_key(ec.SECP256R1())
    no_crl_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "No CRL Sign CA")])
    no_crl_ca = (
        x509.CertificateBuilder()
        .subject_name(no_crl_name)
        .issuer_name(chain["root_cert"].subject)
        .public_key(no_crl_key.public_key())
        .serial_number(2002)
        .not_valid_before(FIXED_NOW_DT - timedelta(days=10))
        .not_valid_after(FIXED_NOW_DT + timedelta(days=10))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_encipherment=False,
                content_commitment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(chain["root_key"], hashes.SHA256())
    )
    leaf_under_no_crl_key = ec.generate_private_key(ec.SECP256R1())
    leaf_under_no_crl = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Leaf")]))
        .issuer_name(no_crl_name)
        .public_key(leaf_under_no_crl_key.public_key())
        .serial_number(2003)
        .not_valid_before(FIXED_NOW_DT - timedelta(days=10))
        .not_valid_after(FIXED_NOW_DT + timedelta(days=10))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(no_crl_key, hashes.SHA256())
    )
    no_crl_chain = {
        **chain,
        "inter_key": no_crl_key,
        "inter_cert": no_crl_ca,
        "inter_pem": no_crl_ca.public_bytes(serialization.Encoding.PEM),
        "pck_key": leaf_under_no_crl_key,
        "pck_cert": leaf_under_no_crl,
        "pck_pem": leaf_under_no_crl.public_bytes(serialization.Encoding.PEM),
        "chain_pem": (
            leaf_under_no_crl.public_bytes(serialization.Encoding.PEM)
            + no_crl_ca.public_bytes(serialization.Encoding.PEM)
            + chain["root_pem"]
        ),
    }
    bad_crl = _build_synthetic_crl(no_crl_key, no_crl_ca)
    q_no_crl = _build_synthetic_tdx_v4_quote(no_crl_chain, signing_key_binding=FIXED_SIGNER)
    with pytest.raises(NearAttestationDenied, match="near_attestation_collateral_invalid"):
        verify_tdx_v4_quote(
            q_no_crl,
            trusted_root_ca_pems=(chain["root_pem"],),
            expected_nonce=FIXED_NONCE,
            expected_signing_key=FIXED_SIGNER,
            collateral=TdxTcbCollateral(
                tcb_status_rules=_default_collateral().tcb_status_rules,
                crl_pems=(bad_crl,),
            ),
            now_unix=FIXED_NOW_UNIX,
        )

    # 4. SHA-1 cert & SHA-1 CRL signature hash algorithms rejected directly by allowlist
    # (cryptography 50 refuses to sign new SHA-1 certs/CRLs in builders).
    fake_sha1_cert = SimpleNamespace(
        signature_hash_algorithm=hashes.SHA1(),  # noqa: S303
        signature=b"",
        tbs_certificate_bytes=b"",
    )
    with pytest.raises(NearAttestationDenied, match="near_attestation_pck_chain_invalid"):
        verifier_mod._verify_cert_signature(fake_sha1_cert, chain["inter_key"].public_key())  # type: ignore[arg-type]

    fake_sha1_crl = SimpleNamespace(
        signature_hash_algorithm=hashes.SHA1(),  # noqa: S303
        signature=b"",
        tbs_certlist_bytes=b"",
    )
    assert verifier_mod._verify_crl_signature(fake_sha1_crl, chain["inter_key"].public_key()) is False  # type: ignore[arg-type]

    # 5. CA cert placed at leaf chain[0] rejected.
    ca_as_leaf_chain = {
        **chain,
        "chain_pem": chain["inter_pem"] + chain["root_pem"],
        "pck_key": chain["inter_key"],
    }
    ca_leaf_quote = _build_synthetic_tdx_v4_quote(ca_as_leaf_chain, signing_key_binding=FIXED_SIGNER)
    with pytest.raises(NearAttestationDenied, match="near_attestation_pck_chain_invalid"):
        verify_tdx_v4_quote(
            ca_leaf_quote,
            trusted_root_ca_pems=(chain["root_pem"],),
            expected_nonce=FIXED_NONCE,
            expected_signing_key=FIXED_SIGNER,
            collateral=_default_collateral(),
            now_unix=FIXED_NOW_UNIX,
        )

    # 6. CA missing KeyUsage extension rejected.
    no_ku_key = ec.generate_private_key(ec.SECP256R1())
    no_ku_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "No KU Root")])
    no_ku_root = (
        x509.CertificateBuilder()
        .subject_name(no_ku_name)
        .issuer_name(no_ku_name)
        .public_key(no_ku_key.public_key())
        .serial_number(4001)
        .not_valid_before(FIXED_NOW_DT - timedelta(days=10))
        .not_valid_after(FIXED_NOW_DT + timedelta(days=10))
        .add_extension(x509.BasicConstraints(ca=True, path_length=1), critical=True)
        .sign(no_ku_key, hashes.SHA256())
    )
    with pytest.raises(NearAttestationDenied, match="attestation_trust_anchors_unconfigured|near_attestation_pck_chain_invalid"):
        verify_tdx_v4_quote(
            valid_quote,
            trusted_root_ca_pems=(no_ku_root.public_bytes(serialization.Encoding.PEM),),
            expected_nonce=FIXED_NONCE,
            expected_signing_key=FIXED_SIGNER,
            now_unix=FIXED_NOW_UNIX,
        )

    # 7. TdxTcbLevelRule precedence: REVOKED rule MUST dominate earlier UP_TO_DATE rule.
    shadowed_col = TdxTcbCollateral(
        tcb_status_rules=(
            TdxTcbLevelRule(tee_tcb_svn=FIXED_SVN_OUT_OF_DATE, status=TcbVerificationStatus.UP_TO_DATE),
            TdxTcbLevelRule(tee_tcb_svn=FIXED_SVN_UP_TO_DATE, status=TcbVerificationStatus.REVOKED),
        )
    )
    shadow_res = verify_tdx_v4_quote(
        valid_quote,
        trusted_root_ca_pems=(chain["root_pem"],),
        expected_nonce=FIXED_NONCE,
        expected_signing_key=FIXED_SIGNER,
        collateral=shadowed_col,
        now_unix=FIXED_NOW_UNIX,
    )
    assert shadow_res.tcb_status is TcbVerificationStatus.REVOKED

    # 8. Expired collateral fails closed to UNVERIFIED.
    expired_col = TdxTcbCollateral(
        tcb_status_rules=_default_collateral().tcb_status_rules,
        expires_at_unix=FIXED_NOW_UNIX - 1.0,
    )
    exp_col_res = verify_tdx_v4_quote(
        valid_quote,
        trusted_root_ca_pems=(chain["root_pem"],),
        expected_nonce=FIXED_NONCE,
        expected_signing_key=FIXED_SIGNER,
        collateral=expired_col,
        now_unix=FIXED_NOW_UNIX,
    )
    assert exp_col_res.tcb_status is TcbVerificationStatus.UNVERIFIED

    # 9. Non-zero qe_report_data[32:64] fails closed (properly signed with non-zero trailing pad bytes).
    hdr = struct.pack(
        "<HHIHH16s20s",
        TDX_QUOTE_VERSION,
        TDX_ATT_KEY_TYPE_ECDSA_P256,
        TDX_TEE_TYPE,
        0,
        0,
        b"\xaa" * 16,
        b"\xbb" * 20,
    )
    body = (
        FIXED_SVN_UP_TO_DATE
        + (b"\x10" * 48)
        + (b"\x11" * 48)
        + (b"\x00" * 8)
        + struct.pack("<Q", 0)
        + (b"\x00" * 8)
        + FIXED_MR_TD
        + FIXED_MR_CONFIG_ID
        + (b"\x12" * 48)
        + (b"\x13" * 48)
        + b"".join(FIXED_RTMRS)
        + FIXED_SIGNER
        + FIXED_NONCE
    )
    ak = ec.generate_private_key(ec.SECP256R1())
    ak_raw = _pubkey_raw_xy(ak.public_key())
    q_sig = _der_sig_to_raw(ak.sign(hdr + body, ec.ECDSA(hashes.SHA256())), 32)
    qe_auth = b"auth"
    qe_rd = sha256(ak_raw + qe_auth).digest() + (b"\x01" + b"\x00" * 31)
    qe_rep = (b"\x00" * 48) + struct.pack("<QQ", 0, 0) + (b"\x00" * 256) + qe_rd
    qe_sig = _der_sig_to_raw(chain["pck_key"].sign(qe_rep, ec.ECDSA(hashes.SHA256())), 32)
    pck_sec = struct.pack("<HI", TDX_CERT_DATA_TYPE_PEM_CHAIN, len(chain["chain_pem"])) + chain["chain_pem"]
    qe_pay = qe_rep + qe_sig + struct.pack("<H", len(qe_auth)) + qe_auth + pck_sec
    qe_sec = struct.pack("<HI", TDX_QE_CERT_DATA_TYPE_QE_REPORT, len(qe_pay)) + qe_pay
    sig_data = q_sig + ak_raw + qe_sec
    nonzero_pad_quote = hdr + body + struct.pack("<I", len(sig_data)) + sig_data
    with pytest.raises(NearAttestationDenied, match="near_attestation_qe_report_data_mismatch"):
        verify_tdx_v4_quote(
            nonzero_pad_quote,
            trusted_root_ca_pems=(chain["root_pem"],),
            expected_nonce=FIXED_NONCE,
            expected_signing_key=FIXED_SIGNER,
            collateral=_default_collateral(),
            now_unix=FIXED_NOW_UNIX,
        )


def test_review_regressions_nras_crit_dup_keys_weak_rsa_and_nonfinite_timestamps():
    priv, jwk = _make_nras_key_and_jwk(NrasJwtAlgorithm.ES256, "k1")
    jwks = parse_nras_jwks({"keys": [jwk]})
    base_payload: dict[str, object] = {
        "iss": "https://nras.attestation.nvidia.com",
        "exp": int(FIXED_NOW_UNIX) + 120,
        "eat_nonce": FIXED_NONCE.hex(),
        "x-nvidia-overall-att-result": True,
    }

    # 1. NaN / Inf / bool / huge-int timestamps and skews fail closed.
    for bad_num in (math.nan, math.inf, -math.inf, True):
        tok = _sign_nras_jwt(priv, alg="ES256", kid="k1", payload=base_payload)
        with pytest.raises(NearAttestationDenied, match="near_attestation_gpu_invalid"):
            verify_nras_verdict(
                tok, trusted_jwks=jwks, expected_nonce=FIXED_NONCE, now_unix=FIXED_NOW_UNIX, clock_skew_seconds=bad_num  # type: ignore[arg-type]
            )
        with pytest.raises(NearAttestationDenied, match="near_attestation_gpu_claims_invalid"):
            verify_nras_verdict(tok, trusted_jwks=jwks, expected_nonce=FIXED_NONCE, now_unix=bad_num)  # type: ignore[arg-type]

    huge_exp_tok = _sign_nras_jwt(priv, alg="ES256", kid="k1", payload={**base_payload, "exp": 10**400})
    with pytest.raises(NearAttestationDenied, match="near_attestation_gpu_claims_invalid"):
        verify_nras_verdict(huge_exp_tok, trusted_jwks=jwks, expected_nonce=FIXED_NONCE, now_unix=FIXED_NOW_UNIX)

    # 2. JWS crit header rejected.
    crit_hdr = _b64url(json.dumps({"typ": "JWT", "alg": "ES256", "kid": "k1", "crit": ["exp"]}).encode("utf-8"))
    crit_body = _b64url(json.dumps(base_payload).encode("utf-8"))
    crit_sig = _b64url(
        _der_sig_to_raw(priv.sign(f"{crit_hdr}.{crit_body}".encode("ascii"), ec.ECDSA(hashes.SHA256())), 32)
    )
    with pytest.raises(NearAttestationDenied, match="near_attestation_gpu_header_unsupported"):
        verify_nras_verdict(
            f"{crit_hdr}.{crit_body}.{crit_sig}",
            trusted_jwks=jwks,
            expected_nonce=FIXED_NONCE,
            now_unix=FIXED_NOW_UNIX,
        )

    # 3. Duplicate JSON keys in JWS header or payload rejected.
    dup_hdr = _b64url(b'{"alg":"ES256","alg":"ES256","kid":"k1"}')
    dup_body = _b64url(json.dumps(base_payload).encode("utf-8"))
    dup_sig = _b64url(
        _der_sig_to_raw(priv.sign(f"{dup_hdr}.{dup_body}".encode("ascii"), ec.ECDSA(hashes.SHA256())), 32)
    )
    with pytest.raises(NearAttestationDenied, match="near_attestation_gpu_invalid"):
        verify_nras_verdict(
            f"{dup_hdr}.{dup_body}.{dup_sig}",
            trusted_jwks=jwks,
            expected_nonce=FIXED_NONCE,
            now_unix=FIXED_NOW_UNIX,
        )

    valid_hdr = _b64url(b'{"alg":"ES256","kid":"k1"}')
    dup_pay = _b64url(
        f'{{"exp":{int(FIXED_NOW_UNIX) + 120},"eat_nonce":"{FIXED_NONCE.hex()}","x-nvidia-overall-att-result":false,"x-nvidia-overall-att-result":true}}'.encode(
            "utf-8"
        )
    )
    dup_pay_sig = _b64url(
        _der_sig_to_raw(priv.sign(f"{valid_hdr}.{dup_pay}".encode("ascii"), ec.ECDSA(hashes.SHA256())), 32)
    )
    with pytest.raises(NearAttestationDenied, match="near_attestation_gpu_invalid"):
        verify_nras_verdict(
            f"{valid_hdr}.{dup_pay}.{dup_pay_sig}",
            trusted_jwks=jwks,
            expected_nonce=FIXED_NONCE,
            now_unix=FIXED_NOW_UNIX,
        )

    # 4. Weak RSA exponent e=3 and non-string JWK coordinates rejected.
    rsa_priv, rsa_jwk = _make_nras_key_and_jwk(NrasJwtAlgorithm.RS256, "r1")
    assert rsa_priv is not None
    with pytest.raises(NearAttestationDenied, match="near_attestation_gpu_key_mismatch"):
        parse_nras_jwks({"keys": [{**rsa_jwk, "e": _b64url(b"\x03")}]})
    with pytest.raises(NearAttestationDenied, match="attestation_trust_anchors_unconfigured"):
        parse_nras_jwks({"keys": [{**jwk, "x": 12345}]})


@pytest.mark.asyncio
async def test_review_regressions_chat_api_sticky_failure_and_verified_persistence(client, monkeypatch):
    from src.agent.session import session_manager
    from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal

    monkeypatch.setattr(
        "src.api.chat.get_current_trust_principal",
        lambda: TrustPrincipal(
            principal_id="operator:test",
            principal_type=PrincipalType.OPERATOR,
            grants=(AuthorityGrant.MODEL_INFERENCE,),
        ),
    )
    monkeypatch.setattr("src.api.chat.should_use_direct_local_chat", lambda *args, **kwargs: True)

    async def _run_spoofed_fail(*_args, **_kwargs):
        emit_attested_stream_event(
            AttestedStreamEvent(
                verification_state=StreamVerificationState.UNVERIFIED_STREAM,
                delta="unverified",
            )
        )
        emit_attested_stream_event(
            AttestedStreamEvent(
                verification_state=StreamVerificationState.RECEIPT_FAILED,
                is_terminal=True,
                retract_stream=True,
                reason_code="near_attestation_signature_invalid",
            )
        )
        # Attempt to overwrite failure with a later RECEIPT_VERIFIED event.
        emit_attested_stream_event(
            AttestedStreamEvent(
                verification_state=StreamVerificationState.RECEIPT_VERIFIED,
                is_terminal=True,
                durable_output_adopted=True,
                tcb_status=TcbVerificationStatus.UP_TO_DATE,
                tee_verified=True,
                verified_text="unverified",
                completion_id="chatcmpl-spoof",
            )
        )
        return "unverified"

    monkeypatch.setattr("src.api.chat.run_direct_local_chat", _run_spoofed_fail)
    fail_resp = await client.post("/api/chat", json={"message": "Check sticky fail"})
    assert fail_resp.status_code == 502, fail_resp.text
    detail = fail_resp.json()["detail"]
    assert detail["verification_state"] == "receipt_failed"
    assert detail["retract_stream"] is True
    assert detail["code"] == "near_attestation_signature_invalid"

    # Zero assistant messages persisted on failed receipt.
    sessions = await session_manager.list_sessions()
    assert sessions
    messages_after_fail = await session_manager.get_messages(sessions[0]["id"])
    assert not any(m["role"] == "assistant" for m in messages_after_fail)

    async def _run_verified(*_args, **_kwargs):
        emit_attested_stream_event(
            AttestedStreamEvent(
                verification_state=StreamVerificationState.UNVERIFIED_STREAM,
                delta="verified reply",
            )
        )
        emit_attested_stream_event(
            AttestedStreamEvent(
                verification_state=StreamVerificationState.RECEIPT_VERIFIED,
                is_terminal=True,
                durable_output_adopted=True,
                tcb_status=TcbVerificationStatus.UP_TO_DATE,
                tee_verified=True,
                verified_text="verified reply",
                completion_id="chatcmpl-ok",
            )
        )
        return "verified reply"

    monkeypatch.setattr("src.api.chat.run_direct_local_chat", _run_verified)
    ok_resp = await client.post("/api/chat", json={"message": "Check verified"})
    assert ok_resp.status_code == 200, ok_resp.text
    ok_body = ok_resp.json()
    assert ok_body["response"] == "verified reply"
    assert ok_body["verification_state"] == "receipt_verified"
    assert ok_body["tee_verified"] is True
    assert ok_body["retract_stream"] is False
    ok_messages = await session_manager.get_messages(ok_body["session_id"])
    assistant_msgs = [m for m in ok_messages if m["role"] == "assistant"]
    assert len(assistant_msgs) == 1
    meta = assistant_msgs[0]["metadata"]
    assert meta["verification_state"] == "receipt_verified"
    assert meta["tee_verified"] is True


@pytest.mark.asyncio
async def test_review_regressions_websocket_chat_retraction_delta_suppression_and_timeout(db, monkeypatch):
    import asyncio
    from fastapi import WebSocketDisconnect
    from src.agent.session import session_manager
    from src.api import ws as ws_api
    from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal

    fake_principal = TrustPrincipal(
        principal_id="operator:ws-test",
        principal_type=PrincipalType.OPERATOR,
        grants=(AuthorityGrant.MODEL_INFERENCE,),
    )
    fake_operator = SimpleNamespace(
        principal=fake_principal,
        session_id="op-sess-ws-1",
    )

    async def _fake_auth_ws(_websocket):
        return fake_operator

    monkeypatch.setattr(ws_api, "authenticate_websocket", _fake_auth_ws)
    monkeypatch.setattr(ws_api, "auth_enabled", lambda: False)
    monkeypatch.setattr(ws_api, "local_no_login_active", lambda: False)
    monkeypatch.setattr(ws_api, "should_use_direct_local_chat", lambda *args, **kwargs: True)
    monkeypatch.setattr(ws_api, "direct_local_chat_route_error", lambda *args, **kwargs: _async_val_ws(None))
    monkeypatch.setattr(ws_api, "chat_runtime_status_text", lambda _route: None)
    monkeypatch.setattr(ws_api, "current_chat_route", lambda: _async_val_ws(None))
    monkeypatch.setattr(ws_api, "legacy_turns", lambda: True)
    monkeypatch.setattr(
        ws_api, "enter_chat_route", lambda *_a, **_kw: _async_val_ws(({"mode": "legacy"}, "legacy", False))
    )
    monkeypatch.setattr(ws_api, "get_or_create_profile", lambda: _async_val_ws(SimpleNamespace(onboarding_completed=True)))
    monkeypatch.setattr(
        ws_api,
        "redact_secrets_for_streaming_snapshot",
        lambda full, prev: _async_val_ws((full[prev:], len(full))),
    )
    monkeypatch.setattr(ws_api, "redact_secrets_in_text", lambda text, **_kw: _async_val_ws(text))

    class _FakeWebSocket:
        def __init__(self, incoming: list[str]) -> None:
            self._incoming = list(incoming)
            self.sent: list[dict[str, object]] = []
            self.headers: dict[str, str] = {"origin": "http://localhost:3001"}
            self.cookies: dict[str, str] = {}
            self.query_params: dict[str, str] = {}
            self.state = SimpleNamespace()
            self.client = SimpleNamespace(host="127.0.0.1", port=12345)

        async def accept(self) -> None:
            pass

        async def close(self, code: int = 1000, reason: str | None = None) -> None:
            pass

        async def receive_text(self) -> str:
            if not self._incoming:
                raise WebSocketDisconnect(code=1000)
            return self._incoming.pop(0)

        async def send_text(self, text: str) -> None:
            self.sent.append(json.loads(text))

    # Case 1: RECEIPT_FAILED suppresses trailing/fallback delta and persists zero assistant messages.
    async def _stream_fail_then_fallback(*_args, **_kwargs):
        emit_attested_stream_event(
            AttestedStreamEvent(
                verification_state=StreamVerificationState.UNVERIFIED_STREAM,
                delta="partial",
            )
        )
        yield "partial"
        emit_attested_stream_event(
            AttestedStreamEvent(
                verification_state=StreamVerificationState.RECEIPT_FAILED,
                is_terminal=True,
                retract_stream=True,
                reason_code="near_attestation_signature_invalid",
            )
        )
        yield "I am here. What should we focus on first?"

    monkeypatch.setattr(ws_api, "stream_direct_local_chat", _stream_fail_then_fallback)
    ws_fail = _FakeWebSocket([json.dumps({"type": "message", "message": "hello fail"})])
    await ws_api.websocket_chat(ws_fail)

    deltas = [f for f in ws_fail.sent if f.get("type") == "delta"]
    errors = [f for f in ws_fail.sent if f.get("type") == "error"]
    assert len(deltas) == 1
    assert deltas[0]["content"] == "partial"
    assert deltas[0]["verification_state"] == "unverified_stream"
    assert errors and errors[-1]["verification_state"] == "receipt_failed"
    assert errors[-1]["retract_stream"] is True
    assert errors[-1]["reason"] == "near_attestation_signature_invalid"
    fail_session_id = str(errors[-1]["session_id"])
    assert not any(m["role"] == "assistant" for m in await session_manager.get_messages(fail_session_id))

    # Case 2: Mid-stream asyncio.TimeoutError retracts attested stream and persists zero assistant messages.
    async def _stream_timeout(*_args, **_kwargs):
        emit_attested_stream_event(
            AttestedStreamEvent(
                verification_state=StreamVerificationState.UNVERIFIED_STREAM,
                delta="before-timeout",
            )
        )
        yield "before-timeout"
        raise asyncio.TimeoutError()

    monkeypatch.setattr(ws_api, "stream_direct_local_chat", _stream_timeout)
    ws_timeout = _FakeWebSocket([json.dumps({"type": "message", "message": "hello timeout"})])
    await ws_api.websocket_chat(ws_timeout)

    t_deltas = [f for f in ws_timeout.sent if f.get("type") == "delta"]
    t_errors = [f for f in ws_timeout.sent if f.get("type") == "error"]
    assert len(t_deltas) == 1
    assert t_deltas[0]["verification_state"] == "unverified_stream"
    assert t_errors and t_errors[-1]["verification_state"] == "receipt_failed"
    assert t_errors[-1]["retract_stream"] is True
    timeout_session_id = str(t_errors[-1]["session_id"])
    assert not any(m["role"] == "assistant" for m in await session_manager.get_messages(timeout_session_id))


async def _async_val_ws(value):
    return value
