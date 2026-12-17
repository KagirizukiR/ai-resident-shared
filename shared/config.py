"""shared.config: 設定ファイル読み込み。秘密情報は設定へ直書きさせない。

対応形式はJSONとTOML（標準ライブラリのみ）。
秘密情報は "env:変数名" という参照だけを許可し、実値は実行時に
環境変数から読む。設定ファイル自体には実値を残さない。
"""
from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path
from typing import Any

_SECRET_HINTS = ("token", "secret", "password", "api_key", "signing_key",
                 "signing_private_key", "private_key")


class ConfigError(ValueError):
    pass


def _check_no_inline_secrets(value: Any, path: str = "") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            lowered = str(key).lower()
            here = f"{path}.{key}" if path else str(key)
            if any(hint in lowered for hint in _SECRET_HINTS):
                if not (isinstance(item, str) and item.startswith("env:")):
                    raise ConfigError(
                        f"{here}: secrets must be env:NAME references, "
                        "never inline values")
            _check_no_inline_secrets(item, here)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _check_no_inline_secrets(item, f"{path}[{index}]")


def load_config(path: str) -> dict:
    """JSON/TOML設定を読み、秘密情報の直書きがあれば拒否する。"""
    file = Path(path).expanduser()
    if file.suffix == ".json":
        data = json.loads(file.read_text(encoding="utf-8"))
    elif file.suffix == ".toml":
        data = tomllib.loads(file.read_text(encoding="utf-8"))
    else:
        raise ConfigError(f"unsupported config format: {file.suffix}")
    if not isinstance(data, dict):
        raise ConfigError("config root must be a table/object")
    _check_no_inline_secrets(data)
    return data


def resolve_secret_ref(ref: str) -> str:
    """'env:NAME' 参照を実値へ解決する。未設定なら明示的に失敗する。"""
    if not isinstance(ref, str) or not ref.startswith("env:"):
        raise ConfigError("secret reference must look like env:NAME")
    name = ref[4:].strip()
    if not name:
        raise ConfigError("secret reference must look like env:NAME")
    value = os.environ.get(name, "")
    if not value:
        raise ConfigError(f"environment variable is not set: {name}")
    return value


def require(config: dict, dotted: str) -> Any:
    """'edge.channels' のような点区切りで必須項目を取り出す。"""
    current: Any = config
    for part in dotted.split("."):
        if not isinstance(current, dict) or part not in current:
            raise ConfigError(f"missing required config: {dotted}")
        current = current[part]
    return current


def load_env_file(path: str, environ=None) -> list[str]:
    """systemd EnvironmentFile 形式を読み、未設定の変数だけ補う。

    起動前チェック（--check）を手動実行する経路用。`env $(cat |
    xargs)` は雛形のコメント行で壊れ、秘密値がプロセス引数へ
    露出するため使わない。コメント・空行を読み飛ばし、値は
    そのまま（前後の引用符だけ外す）扱う。シェルとして評価
    しないため、値に $(...) があっても実行されない。不正行は
    行番号だけを示して拒否し、値は出さない。戻り値は補った
    変数名の一覧（値は含めない）。
    """
    env = os.environ if environ is None else environ
    loaded = []
    text = Path(path).expanduser().read_text(encoding="utf-8")
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.partition("=")
        name = name.strip()
        if not sep or not name.replace("_", "").isalnum() \
                or name[0].isdigit():
            raise ConfigError(
                f"invalid env file line {lineno}: expected NAME=value")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] \
                and value[0] in ("'", '"'):
            value = value[1:-1]
        if name not in env:
            env[name] = value
            loaded.append(name)
    return loaded


__all__ = ["ConfigError", "load_config", "load_env_file", "require",
           "resolve_secret_ref"]
