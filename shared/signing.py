"""CoreとEdgeで共有する指示署名契約（Ed25519非対称署名）。

Coreが秘密鍵（32バイトseed）で署名し、Edgeは公開鍵（32バイト）で
検証だけを行う。顧客VM側に秘密鍵は存在しないため、Edge配布物と
公開鍵を入手しても指示を偽造できない。旧HMAC共通鍵方式の署名は
形式（接頭辞と長さ）が異なるため検証で拒否される。

署名対象は指示の正規化表現（canonical JSON）であり、テナント、
指示ID、冪等キー、Core行動、配送行動、宛先、返信先、本文ハッシュ、
有効期限、モデル、推定円をすべて含む。

このモジュールはstateを持たないleafであり、core/edge/integrationの
いずれもimportしない。鍵そのものは扱わず、呼び出し側が注入する。
Edge配布物に入るのはこの検証コードと公開鍵だけであり、秘密鍵の
実値は配布物・repo・CIのいずれにも入れない（checks配布物検査で担保）。

差し替え境界:
- 暗号演算そのものは Ed25519Backend の内側だけに置く。鍵形式の検証、
  署名対象の正規化、小位数点・非正規Sの厳格判定、旧形式の拒否は
  契約層（このモジュールの公開関数）が持ち、バックエンドを替えても
  判定は変わらない。
- 現在の ACTIVE_BACKEND は PyNaCl（libsodium）実装である
  （2026-12-17差し替え。使い捨て鍵で check_backend_compatibility()
  全項目とRFC 8032テストベクタを通し、公開鍵導出・署名が純Python
  実装と完全一致し、既存署名を検証できることを確認済み）。
  PyNaClが入っていない環境では純Python実装へ落ちるが、それは
  導入漏れの可視化用であり、本番の正規経路ではない。導入手順は
  deploy/docs/INSTALL.md、鍵管理は deploy/docs/KEY_MANAGEMENT.md。
- 鍵形式（32バイトseed／32バイト公開鍵）と署名形式
  （ed25519:<128hex>）は差し替え前後で同じであり、既存鍵と
  既存署名はそのまま使える。ロールバックは ACTIVE_BACKEND を
  純Python実装へ戻すだけで、鍵操作は要らない。

実装上の限界（重要）:
- 純Pythonバックエンド（フォールバック／ロールバック用）は
  RFC 8032の定義に沿って拡張座標のtwisted Edwards演算で実装し、
  RFC 8032テストベクタで検証しているが、多倍長整数演算と分岐は
  定数時間ではない。秘密鍵を使う署名処理にはタイミング等の
  サイドチャネル耐性が無く、性能もネイティブ実装に劣る。
  本番ではPyNaCl導入を必須とし、純Python経路で運用しない。
- 検証は小位数点の公開鍵・Rと非正規Sを拒否する厳格側の判定であり、
  ZIP 215の緩い受理とは異なる。Coreが生成する署名はどちらでも通る。
  この厳格判定は契約層でバックエンド呼び出し前に行うため、緩い受理を
  するライブラリへ替えても受理範囲は広がらない。
"""
from __future__ import annotations

import hashlib
import json
import secrets
from functools import lru_cache
from typing import Iterable, Protocol, runtime_checkable

SIGNATURE_VERSION = "ai-resident-instruction-v2"
SIGNATURE_ALGORITHM = "ed25519"
_SIGNATURE_PREFIX = "ed25519:"

# --- Ed25519パラメータ（RFC 8032） -------------------------------------
_Q = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _Q - 2, _Q)) % _Q
_I = pow(2, (_Q - 1) // 4, _Q)

Point = tuple[int, int, int, int]  # 拡張座標 (X, Y, Z, T), x=X/Z, y=Y/Z
_IDENTITY: Point = (0, 1, 1, 0)


def _xrecover(y: int, sign: int) -> int:
    """y座標とxの符号ビットからxを復元する。曲線上に無ければ例外。"""
    if y >= _Q:
        raise ValueError("non-canonical y coordinate")
    yy = y * y % _Q
    xx = (yy - 1) * pow(_D * yy + 1, _Q - 2, _Q) % _Q
    x = pow(xx, (_Q + 3) // 8, _Q)
    if (x * x - xx) % _Q != 0:
        x = x * _I % _Q
    if (x * x - xx) % _Q != 0:
        raise ValueError("point is not on the curve")
    if x == 0 and sign:
        raise ValueError("invalid sign bit for x=0")
    if (x & 1) != sign:
        x = _Q - x
    return x


def _base_point() -> Point:
    by = 4 * pow(5, _Q - 2, _Q) % _Q
    bx = _xrecover(by, 0)
    return (bx, by, 1, bx * by % _Q)


_BASE = _base_point()


def _point_add(p: Point, q: Point) -> Point:
    # a=-1 の twisted Edwards 拡張座標加算（Hisil et al.）。
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = (y1 - x1) * (y2 - x2) % _Q
    b = (y1 + x1) * (y2 + x2) % _Q
    c = 2 * _D * t1 * t2 % _Q
    d = 2 * z1 * z2 % _Q
    e = (b - a) % _Q
    f = (d - c) % _Q
    g = (d + c) % _Q
    h = (b + a) % _Q
    return (e * f % _Q, g * h % _Q, f * g % _Q, e * h % _Q)


def _point_double(p: Point) -> Point:
    x, y, z, _t = p
    a = x * x % _Q
    b = y * y % _Q
    c = 2 * z * z % _Q
    d = (-a) % _Q
    e = ((x + y) * (x + y) - a - b) % _Q
    g = (d + b) % _Q
    f = (g - c) % _Q
    h = (d - b) % _Q
    return (e * f % _Q, g * h % _Q, f * g % _Q, e * h % _Q)


def _scalarmult(point: Point, scalar: int) -> Point:
    result = _IDENTITY
    addend = point
    while scalar:
        if scalar & 1:
            result = _point_add(result, addend)
        addend = _point_double(addend)
        scalar >>= 1
    return result


@lru_cache(maxsize=1)
def _base_table() -> tuple[tuple[Point, ...], ...]:
    """固定基点の4ビット窓テーブル（署名・検証の高速化）。"""
    table = []
    window_base = _BASE
    for _ in range(64):
        row = [_IDENTITY]
        for _ in range(15):
            row.append(_point_add(row[-1], window_base))
        table.append(tuple(row))
        for _ in range(4):
            window_base = _point_double(window_base)
    return tuple(table)


def _scalarmult_base(scalar: int) -> Point:
    result = _IDENTITY
    table = _base_table()
    for index in range(64):
        digit = (scalar >> (4 * index)) & 0xF
        if digit:
            result = _point_add(result, table[index][digit])
    return result


def _encode_point(point: Point) -> bytes:
    x, y, z, _t = point
    inv_z = pow(z, _Q - 2, _Q)
    affine_x = x * inv_z % _Q
    affine_y = y * inv_z % _Q
    bits = affine_y | ((affine_x & 1) << 255)
    return bits.to_bytes(32, "little")


@lru_cache(maxsize=256)
def _decode_point(data: bytes) -> Point:
    if len(data) != 32:
        raise ValueError("encoded point must be 32 bytes")
    bits = int.from_bytes(data, "little")
    sign = bits >> 255
    y = bits & ((1 << 255) - 1)
    x = _xrecover(y, sign)
    return (x, y, 1, x * y % _Q)


def _points_equal(p: Point, q: Point) -> bool:
    return ((p[0] * q[2] - q[0] * p[2]) % _Q == 0
            and (p[1] * q[2] - q[1] * p[2]) % _Q == 0)


def _is_small_order(point: Point) -> bool:
    return _points_equal(_scalarmult(point, 8), _IDENTITY)


def _clamp(digest_half: bytes) -> int:
    value = int.from_bytes(digest_half, "little")
    value &= (1 << 254) - 8
    value |= 1 << 254
    return value


# --- 鍵の形式 ------------------------------------------------------------

def _coerce_key(value: bytes | str, *, kind: str) -> bytes:
    """鍵を32バイトへ正規化する。strは64文字hexとして読む。"""
    if isinstance(value, str):
        text = value.strip()
        try:
            raw = bytes.fromhex(text)
        except ValueError:
            raise ValueError(
                f"{kind} key must be 32 bytes or 64 hex characters"
            ) from None
    elif isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
    else:
        raise ValueError(f"{kind} key must be bytes or hex string")
    if len(raw) != 32:
        raise ValueError(
            f"{kind} key must be 32 bytes (got {len(raw)}); "
            "legacy shared-secret keys are not accepted")
    return raw


def decode_private_key(value: bytes | str) -> bytes:
    """秘密鍵seed（32バイト / 64hex）を検証して返す。Core側専用。"""
    return _coerce_key(value, kind="private")


def decode_public_key(value: bytes | str) -> bytes:
    """公開鍵（32バイト / 64hex）を検証して返す。

    曲線上に無い値と小位数点は、設定ミスとして起動時に弾く。
    """
    raw = _coerce_key(value, kind="public")
    point = _decode_point(raw)
    if _is_small_order(point):
        raise ValueError("public key is a small-order point")
    return raw


def normalize_public_keys(
        value: bytes | str | Iterable[bytes | str]) -> tuple[bytes, ...]:
    """検証用公開鍵の集合へ正規化する。

    ローテーション重複期間は新旧2鍵を渡し、失効は旧鍵を外すことで行う。
    """
    if isinstance(value, (bytes, bytearray, str)):
        keys = (decode_public_key(value),)
    else:
        keys = tuple(decode_public_key(item) for item in value)
    if not keys:
        raise ValueError("at least one verify public key is required")
    # 重複は順序を保って除く。
    return tuple(dict.fromkeys(keys))


def encode_key(key: bytes) -> str:
    """鍵を64文字hexで表す（envファイル・設定への記載形式）。"""
    return _coerce_key(key, kind="key").hex()


def key_fingerprint(public_key: bytes | str) -> str:
    """公開鍵の指紋（帯域外照合用）。秘密情報ではない。"""
    raw = decode_public_key(public_key)
    return hashlib.sha256(raw).hexdigest()


# --- Ed25519バックエンド境界 ---------------------------------------------
#
# 暗号演算はこの境界の内側だけに置く。バックエンドは正規化済みの
# 32バイトseed／32バイト公開鍵／64バイト署名だけを受け取り、鍵形式の
# 検証・厳格判定・署名対象の正規化は契約層が担う。本番ライブラリへの
# 差し替えは、Ed25519Backendを実装してACTIVE_BACKENDを替えるだけで済む。

@runtime_checkable
class Ed25519Backend(Protocol):
    """差し替え可能なEd25519演算の契約。

    derive/signはRFC 8032の決定的演算であり、同じseed・同じ
    メッセージでは実装によらず同じ公開鍵・同じ署名を返すこと。
    verifyは署名方程式の判定だけを行い、小位数点・非正規S等の
    厳格判定は契約層が呼び出し前に済ませる。
    """

    name: str

    def derive_public_key(self, seed: bytes) -> bytes: ...

    def sign(self, message: bytes, seed: bytes) -> bytes: ...

    def verify(self, message: bytes, signature: bytes,
               public_key: bytes) -> bool: ...


class PurePythonEd25519Backend:
    """RFC 8032準拠の純Python実装。定数時間ではない（冒頭の限界参照）。"""

    name = "pure-python-rfc8032"

    def derive_public_key(self, seed: bytes) -> bytes:
        digest = hashlib.sha512(seed).digest()
        return _encode_point(_scalarmult_base(_clamp(digest[:32])))

    def sign(self, message: bytes, seed: bytes) -> bytes:
        digest = hashlib.sha512(seed).digest()
        scalar = _clamp(digest[:32])
        prefix = digest[32:]
        public = _encode_point(_scalarmult_base(scalar))
        nonce = int.from_bytes(
            hashlib.sha512(prefix + message).digest(), "little") % _L
        encoded_r = _encode_point(_scalarmult_base(nonce))
        challenge = int.from_bytes(
            hashlib.sha512(encoded_r + public + message).digest(),
            "little") % _L
        s = (nonce + challenge * scalar) % _L
        return encoded_r + s.to_bytes(32, "little")

    def verify(self, message: bytes, signature: bytes,
               public_key: bytes) -> bool:
        encoded_r, s_bytes = signature[:32], signature[32:]
        s = int.from_bytes(s_bytes, "little")
        point_a = _decode_point(public_key)
        point_r = _decode_point(encoded_r)
        challenge = int.from_bytes(
            hashlib.sha512(encoded_r + public_key + message).digest(),
            "little") % _L
        left = _scalarmult_base(s)
        right = _point_add(point_r, _scalarmult(point_a, challenge))
        return _points_equal(left, right)


class PyNaClEd25519Backend:
    """PyNaCl（libsodium）によるEd25519演算。現在の本番経路。

    libsodiumの定数時間実装を使う。鍵形式の変換はこのアダプタの
    内側で閉じ、入力は契約層で正規化済みの32バイトseed／
    32バイト公開鍵／64バイト署名だけである。秘密鍵の実値は
    保持せず、呼び出しごとにSigningKeyへ渡して捨てる。
    """

    name = "pynacl-libsodium"

    def __init__(self) -> None:
        # import失敗は導入漏れとして呼び出し側へ見せる。
        # ACTIVE_BACKEND選択時のみ純Pythonへ落とす。
        import nacl.exceptions
        import nacl.signing

        self._signing = nacl.signing
        self._exceptions = nacl.exceptions
        import nacl

        self.version = nacl.__version__

    def derive_public_key(self, seed: bytes) -> bytes:
        return bytes(self._signing.SigningKey(seed).verify_key)

    def sign(self, message: bytes, seed: bytes) -> bytes:
        return self._signing.SigningKey(seed).sign(message).signature

    def verify(self, message: bytes, signature: bytes,
               public_key: bytes) -> bool:
        try:
            self._signing.VerifyKey(public_key).verify(
                message, signature)
            return True
        except (self._exceptions.CryptoError, ValueError):
            return False


def _select_active_backend() -> Ed25519Backend:
    """PyNaClがあればそれを、無ければ純Python実装を有効化する。

    純Pythonへの落下は導入漏れでも検証・署名が止まらないための
    安全側の退避であり、本番の正規経路ではない。どちらが有効かは
    ACTIVE_BACKEND.name で機械的に確認できる。
    """
    try:
        return PyNaClEd25519Backend()
    except ImportError:
        return PurePythonEd25519Backend()


# 現在有効なバックエンド。差し替え・ロールバックはここ1か所を替える。
ACTIVE_BACKEND: Ed25519Backend = _select_active_backend()


def _resolve_backend(
        backend: Ed25519Backend | None) -> Ed25519Backend:
    resolved = ACTIVE_BACKEND if backend is None else backend
    name = getattr(resolved, "name", None)
    if not isinstance(name, str) or not name:
        raise ValueError("signing backend must have a non-empty name")
    for method in ("derive_public_key", "sign", "verify"):
        if not callable(getattr(resolved, method, None)):
            raise ValueError(f"signing backend lacks {method}()")
    return resolved


def derive_public_key(private_key: bytes | str, *,
                      backend: Ed25519Backend | None = None) -> bytes:
    seed = decode_private_key(private_key)
    public = _resolve_backend(backend).derive_public_key(seed)
    # バックエンドの出力も契約層で形式検証する（曲線上の点であること）。
    return decode_public_key(public)


def generate_keypair(
        *, backend: Ed25519Backend | None = None) -> tuple[bytes, bytes]:
    """(秘密鍵seed, 公開鍵) を生成する。秘密鍵はCore側でのみ保管する。"""
    seed = secrets.token_bytes(32)
    return seed, derive_public_key(seed, backend=backend)


# --- Ed25519署名・検証（生メッセージ） -----------------------------------

def ed25519_sign(message: bytes, private_key: bytes | str, *,
                 backend: Ed25519Backend | None = None) -> bytes:
    """RFC 8032の決定的署名。64バイトを返す。Core側専用。"""
    seed = decode_private_key(private_key)
    signature = _resolve_backend(backend).sign(bytes(message), seed)
    if not isinstance(signature, (bytes, bytearray)) \
            or len(signature) != 64:
        raise ValueError("signing backend must return a 64-byte signature")
    return bytes(signature)


def ed25519_verify(message: bytes, signature: bytes,
                   public_key: bytes | str, *,
                   backend: Ed25519Backend | None = None) -> bool:
    """署名を検証する。改竄・小位数・非正規Sは拒否。

    厳格判定（公開鍵とRの小位数、非正規S、形式）はバックエンド
    呼び出し前に契約層で行うため、緩い受理をするライブラリへ
    差し替えても受理範囲は広がらない。
    """
    try:
        public = decode_public_key(public_key)
        if len(signature) != 64:
            return False
        encoded_r, s_bytes = signature[:32], signature[32:]
        if int.from_bytes(s_bytes, "little") >= _L:
            return False
        point_r = _decode_point(encoded_r)
        if _is_small_order(point_r):
            return False
        resolved = _resolve_backend(backend)
        return bool(resolved.verify(bytes(message), bytes(signature),
                                    public))
    except (ValueError, TypeError):
        return False


def check_backend_compatibility(
        backend: Ed25519Backend, *, private_key: bytes | str,
        message: bytes = b"ai-resident backend compatibility check",
        existing_signature: bytes | None = None,
        existing_public_key: bytes | str | None = None,
        existing_message: bytes | None = None) -> dict:
    """差し替え候補が現行実装と互換かを確認する（移行前の門）。

    同じ鍵・同じ署名対象で、公開鍵導出と署名が現行実装と完全一致し、
    相互検証が通り、改竄が拒否されることを見る。既存署名を渡した
    場合は、候補バックエンドで既存署名を検証できることも見る。
    private_keyには使い捨て鍵を使うこと。実鍵を渡す必要はない。
    """
    candidate = _resolve_backend(backend)
    reference = PurePythonEd25519Backend()
    seed = decode_private_key(private_key)
    checks: dict[str, bool] = {}
    try:
        reference_public = derive_public_key(seed, backend=reference)
        candidate_public = derive_public_key(seed, backend=candidate)
        checks["derive_public_key_match"] = \
            candidate_public == reference_public
        reference_signature = ed25519_sign(message, seed,
                                           backend=reference)
        candidate_signature = ed25519_sign(message, seed,
                                           backend=candidate)
        checks["signature_match"] = \
            candidate_signature == reference_signature
        checks["candidate_signature_verified_by_reference"] = \
            ed25519_verify(message, candidate_signature, reference_public,
                           backend=reference)
        checks["reference_signature_verified_by_candidate"] = \
            ed25519_verify(message, reference_signature, candidate_public,
                           backend=candidate)
        checks["tampered_message_rejected"] = not ed25519_verify(
            bytes(message) + b"!", candidate_signature, candidate_public,
            backend=candidate)
        if existing_signature is not None:
            if existing_public_key is None or existing_message is None:
                raise ValueError(
                    "existing signature check needs public key and message")
            checks["existing_signature_verified"] = ed25519_verify(
                existing_message, existing_signature, existing_public_key,
                backend=candidate)
    except Exception as exc:  # 候補の例外は互換性なしとして報告する
        return {"backend": candidate.name, "reference": reference.name,
                "ok": False, "checks": checks,
                "error": type(exc).__name__}
    return {"backend": candidate.name, "reference": reference.name,
            "ok": all(checks.values()), "checks": checks, "error": None}


# --- 指示payloadへの署名契約 ---------------------------------------------

def signing_payload(
    *,
    tenant_id: str,
    instruction_id: str,
    idempotency_key: str,
    core_action: str,
    delivery_action: str,
    destination: str,
    reply_to: str | None,
    text: str,
    expires_at: float,
    model: str,
    estimated_yen: float,
) -> dict:
    """署名対象の正規化表現を返す。

    浮動小数点の表記揺れを避けるため、有効期限はミリ秒整数、
    推定円はマイクロ円整数へ正規化する。本文はハッシュで含める。
    """
    return {
        "version": SIGNATURE_VERSION,
        "tenant_id": tenant_id,
        "instruction_id": instruction_id,
        "idempotency_key": idempotency_key,
        "core_action": core_action,
        "delivery_action": delivery_action,
        "destination": destination,
        "reply_to": reply_to,
        "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "expires_at_ms": int(round(float(expires_at) * 1000)),
        "model": model,
        "estimated_yen_micro": int(round(float(estimated_yen) * 1_000_000)),
    }


def canonical_bytes(payload: dict) -> bytes:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def sign_payload(payload: dict, private_key: bytes | str, *,
                 backend: Ed25519Backend | None = None) -> str:
    """Core側でpayloadへ署名する。'ed25519:<128hex>' を返す。"""
    signature = ed25519_sign(canonical_bytes(payload), private_key,
                             backend=backend)
    return _SIGNATURE_PREFIX + signature.hex()


def verify_payload(
        payload: dict, signature: str,
        public_keys: bytes | str | Iterable[bytes | str], *,
        backend: Ed25519Backend | None = None) -> bool:
    """Edge側で公開鍵だけを使って検証する。

    旧HMAC署名（接頭辞なし64hex）は形式不一致として拒否する。
    ローテーション重複期間は複数の公開鍵を受け付け、いずれかで
    検証できれば合格とする。失効した鍵は集合から外す。
    """
    if not isinstance(signature, str) \
            or not signature.startswith(_SIGNATURE_PREFIX):
        return False
    try:
        raw = bytes.fromhex(signature[len(_SIGNATURE_PREFIX):])
    except ValueError:
        return False
    if len(raw) != 64:
        return False
    try:
        keys = normalize_public_keys(public_keys)
    except (ValueError, TypeError):
        return False
    message = canonical_bytes(payload)
    return any(ed25519_verify(message, raw, key, backend=backend)
               for key in keys)
