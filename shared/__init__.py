"""CoreとEdgeで共有する契約と基盤だけを置く。業務ロジックは持たない。"""

from .signing import (
    SIGNATURE_ALGORITHM,
    SIGNATURE_VERSION,
    canonical_bytes,
    decode_public_key,
    key_fingerprint,
    normalize_public_keys,
    signing_payload,
    verify_payload,
)

# 署名関数と秘密鍵処理はここから再輸出しない。Edge側の公開面は
# 公開鍵による検証だけであり、署名はCore側が shared.signing を
# 直接使って行う。
__all__ = [
    "SIGNATURE_ALGORITHM",
    "SIGNATURE_VERSION",
    "canonical_bytes",
    "decode_public_key",
    "key_fingerprint",
    "normalize_public_keys",
    "signing_payload",
    "verify_payload",
]
