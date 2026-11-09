"""Security and redaction helpers for runtime artifacts."""

import os

SENSITIVE_ENV_NAME_MARKERS = ("API_KEY", "TOKEN", "SECRET", "PASSWORD")
REDACTED_VALUE = "<redacted>"


def _normalized_secret_names(secret_env_names):
    return {str(name).upper() for name in (secret_env_names or ())}


def looks_sensitive_env_name(name):
    upper = str(name).upper()
    return any(upper == marker or upper.endswith(marker) or upper.endswith(f"_{marker}") for marker in SENSITIVE_ENV_NAME_MARKERS)


def is_secret_env_name(name, secret_env_names=None):
    upper = str(name).upper()
    return upper in _normalized_secret_names(secret_env_names) or looks_sensitive_env_name(upper)


def configured_secret_env_items(env=None, secret_env_names=None):
    env = os.environ if env is None else env
    configured_names = _normalized_secret_names(secret_env_names)
    items = [
        (name, value)
        for name, value in env.items()
        if str(name).upper() in configured_names and value
    ]
    items.sort(key=lambda item: item[0])
    return items


def detected_secret_env_items(env=None, secret_env_names=None):
    env = os.environ if env is None else env
    items = [
        (name, value)
        for name, value in env.items()
        if is_secret_env_name(name, secret_env_names=secret_env_names) and value
    ]
    items.sort(key=lambda item: item[0])
    return items


def secret_env_summary(env=None, secret_env_names=None):
    names = [name for name, _ in configured_secret_env_items(env=env, secret_env_names=secret_env_names)]
    return {
        "secret_env_count": len(names),
        "secret_env_names": names,
    }


def detected_secret_env_summary(env=None, secret_env_names=None):
    names = [name for name, _ in detected_secret_env_items(env=env, secret_env_names=secret_env_names)]
    return {
        "secret_env_count": len(names),
        "secret_env_names": names,
    }


def _secret_values(env=None, secret_env_names=None):
    items = detected_secret_env_items(env=env, secret_env_names=secret_env_names)
    return sorted((value for _, value in items), key=len, reverse=True)  # 长的先替换，防止短值把长值切开


def _replace_secrets(text, values):
    for value in values:
        text = text.replace(value, REDACTED_VALUE)
    return text


def redact_text(text, env=None, secret_env_names=None):
    return _replace_secrets(str(text), _secret_values(env, secret_env_names))


def redact_artifact(value, key=None, env=None, secret_env_names=None):
    # 密钥列表只算一次：每次保存会话都要走一遍，逐个字符串扫环境变量，长会话下明显变慢
    values = _secret_values(env, secret_env_names)

    def walk(item, item_key):
        if item_key and is_secret_env_name(item_key, secret_env_names=secret_env_names):
            return REDACTED_VALUE
        if isinstance(item, dict):
            return {str(k): walk(v, k) for k, v in item.items()}
        if isinstance(item, (list, tuple)):
            return [walk(v, item_key) for v in item]
        if isinstance(item, str):
            return _replace_secrets(item, values)
        return item

    return walk(value, key)


def shell_env(env=None, allowlist=(), root="."):
    env = os.environ if env is None else env
    filtered = {
        name: env[name]
        for name in allowlist
        if name in env
    }
    filtered["PWD"] = str(root)
    if "PATH" not in filtered and env.get("PATH"):
        filtered["PATH"] = env["PATH"]
    return filtered
