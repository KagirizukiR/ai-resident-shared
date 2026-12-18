"""顧客トークン・検証公開鍵の受け渡し（handoff）形式の契約。

Core側で発行した顧客トークンと、Core指示の検証用公開鍵を、
顧客VMへ一度だけ渡すための単一ファイル形式を定める。

- 用途は customer-edge-to-core-gateway に固定する。別用途の
  ファイルをこの経路で設置できないよう、検証側が用途文字列を
  厳密に照合する。
- tenant_id・接続先・公開鍵・有効期限・トークンは、Core側の
  署名対象payloadへまとめて含める。署名自体はCore側だけが行い
  （このモジュールは検証だけを持つ）、Edge側は同梱公開鍵で
  署名を検証する。
- 同梱公開鍵そのものの真正性は、帯域外で伝えた指紋
  （verify_public_key_fingerprint_sha256）との照合で担保する。
  指紋が合わない受け渡しファイルは設置を拒否する。
- 受け渡しファイルは秘密値を含むため、権限600で作成し、
  設置後は削除する運用を前提とする。有効期限を過ぎた
  ファイルも設置を拒否する（放置された平文の再利用防止）。
"""
from __future__ import annotations

import hashlib
import time

from .signing import decode_public_key, key_fingerprint, verify_payload

HANDOFF_SCHEMA = "ai-resident-handoff/1"
HANDOFF_PURPOSE = "customer-edge-to-core-gateway"

_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}


class HandoffError(ValueError):
    """受け渡しファイルの検証失敗。codeで機械判定できる。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def build_handoff_payload(*, tenant_id: str, customer_token: str,
                          verify_public_key: str,
                          core_host: str, core_port: int,
                          use_tls: bool,
                          pinned_cert_sha256: str = "",
                          issued_at: float,
                          expires_at: float) -> dict:
    """署名対象payloadを組み立てる（署名はCore側が付ける）。

    接続先がloopback以外でTLS無効の組み合わせは、平文トークンが
    別ホストへ出るため発行時点で拒否する。
    """
    if not tenant_id:
        raise HandoffError("tenant_required", "tenant_id is required")
    if not customer_token:
        raise HandoffError("token_required", "customer token is required")
    public_key = decode_public_key(verify_public_key)
    host = str(core_host or "")
    if not host:
        raise HandoffError("host_required", "core host is required")
    if host not in _LOOPBACK_HOSTS and not use_tls:
        raise HandoffError(
            "tls_required",
            "non-loopback core host requires use_tls=true")
    port = int(core_port)
    if not 1 <= port <= 65535:
        raise HandoffError("port_out_of_range",
                           f"core port out of range: {port}")
    pin = "".join(str(pinned_cert_sha256 or "").replace(":", "").split())
    pin = pin.lower()
    if pin and (len(pin) != 64 or any(
            c not in "0123456789abcdef" for c in pin)):
        raise HandoffError(
            "pin_invalid",
            "pinned_cert_sha256 must be a SHA-256 fingerprint")
    if float(expires_at) <= float(issued_at):
        raise HandoffError("expiry_invalid",
                           "expires_at must be after issued_at")
    return {
        "schema": HANDOFF_SCHEMA,
        "purpose": HANDOFF_PURPOSE,
        "tenant_id": tenant_id,
        "customer_token": customer_token,
        "verify_public_key": public_key.hex(),
        "verify_public_key_fingerprint_sha256":
            key_fingerprint(public_key),
        "core_endpoint": {
            "host": host,
            "port": port,
            "use_tls": bool(use_tls),
            "pinned_cert_sha256": pin,
        },
        "issued_at": float(issued_at),
        "expires_at": float(expires_at),
    }


def handoff_metadata(payload: dict) -> dict:
    """秘密値を含まない要約。ログ・標準出力へ出してよいのはこれだけ。"""
    customer_token = str(payload.get("customer_token") or "")
    return {
        "schema": payload.get("schema"),
        "purpose": payload.get("purpose"),
        "tenant_id": payload.get("tenant_id"),
        "verify_public_key_fingerprint_sha256":
            payload.get("verify_public_key_fingerprint_sha256"),
        "core_endpoint": payload.get("core_endpoint"),
        "issued_at": payload.get("issued_at"),
        "expires_at": payload.get("expires_at"),
        "customer_token_length": len(customer_token),
        "customer_token_sha256": hashlib.sha256(
            customer_token.encode("utf-8")).hexdigest()
        if customer_token else None,
    }


def _normalize_fingerprint(value: str) -> str:
    return "".join(str(value or "").replace(":", "").split()).lower()


def verify_handoff(bundle: dict, *, expected_fingerprint: str,
                   expected_tenant_id: str | None = None,
                   now: float | None = None) -> dict:
    """受け渡しファイルを検証し、署名対象payloadを返す。

    照合順序: 形式・用途 → tenant → 指紋（帯域外照合）→
    有効期限 → 署名。どれか一つでも合わなければ HandoffError。
    """
    if not isinstance(bundle, dict):
        raise HandoffError("not_a_table", "handoff bundle must be a table")
    signature = bundle.get("signature")
    payload = {key: value for key, value in bundle.items()
               if key != "signature"}
    if payload.get("schema") != HANDOFF_SCHEMA:
        raise HandoffError(
            "schema_mismatch",
            f"unsupported handoff schema: {payload.get('schema')!r}")
    if payload.get("purpose") != HANDOFF_PURPOSE:
        raise HandoffError(
            "purpose_mismatch",
            f"handoff purpose is not {HANDOFF_PURPOSE}: "
            f"{payload.get('purpose')!r}")
    tenant_id = str(payload.get("tenant_id") or "")
    if not tenant_id:
        raise HandoffError("tenant_required", "tenant_id is required")
    if expected_tenant_id and tenant_id != expected_tenant_id:
        raise HandoffError(
            "tenant_mismatch",
            f"handoff tenant {tenant_id!r} does not match expected "
            f"{expected_tenant_id!r}")
    try:
        public_key = decode_public_key(
            str(payload.get("verify_public_key") or ""))
    except (ValueError, TypeError) as exc:
        raise HandoffError("public_key_invalid",
                           "verify_public_key is not a valid key") from exc
    fingerprint = key_fingerprint(public_key)
    if payload.get("verify_public_key_fingerprint_sha256") != fingerprint:
        raise HandoffError(
            "fingerprint_inconsistent",
            "bundled fingerprint does not match the bundled public key")
    expected = _normalize_fingerprint(expected_fingerprint)
    if not expected:
        raise HandoffError(
            "fingerprint_required",
            "expected fingerprint (out-of-band) is required")
    if fingerprint != expected:
        raise HandoffError(
            "fingerprint_mismatch",
            "public key fingerprint does not match the out-of-band "
            "fingerprint; refusing to install")
    at = time.time() if now is None else float(now)
    try:
        issued_at = float(payload["issued_at"])
        expires_at = float(payload["expires_at"])
    except (KeyError, TypeError, ValueError) as exc:
        raise HandoffError("expiry_invalid",
                           "issued_at/expires_at are required") from exc
    if at > expires_at:
        raise HandoffError(
            "expired",
            "handoff bundle has expired; request a reissue instead of "
            "installing a stale plaintext token")
    if issued_at > at + 300:
        raise HandoffError("issued_in_future",
                           "handoff bundle issued_at is in the future")
    if not str(payload.get("customer_token") or ""):
        raise HandoffError("token_required", "customer token is required")
    endpoint = payload.get("core_endpoint") or {}
    if not isinstance(endpoint, dict):
        raise HandoffError("endpoint_invalid",
                           "core_endpoint must be a table")
    host = str(endpoint.get("host") or "")
    if host not in _LOOPBACK_HOSTS and not endpoint.get("use_tls"):
        raise HandoffError(
            "tls_required",
            "non-loopback core host requires use_tls=true")
    if not verify_payload(payload, str(signature or ""), public_key):
        raise HandoffError(
            "signature_invalid",
            "handoff signature does not verify with the bundled "
            "public key; the bundle may have been tampered with")
    return payload
