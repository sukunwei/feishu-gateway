"""配置层测试（后端选择与 EKA 参数解析）。

沿用仓库现有的「纯脚本」风格：``.venv/bin/python tests/test_config.py``。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import build_settings  # noqa: E402

#: 这些变量每个用例都要从干净状态开始
_ENV_KEYS = (
    "GATEWAY_BACKEND",
    "EKA_BASE_URL",
    "EKA_TIMEOUT",
    "EKA_MODE",
    "EKA_KNOWLEDGE_DATASET_IDS",
    "IRRELEVANT_SHORTCUT",
    "NANZI_MODE",
)


def _settings(**env):
    """在干净环境里构造 Settings（不读仓库里的 .env）。"""
    saved = {key: os.environ.get(key) for key in _ENV_KEYS}
    for key in _ENV_KEYS:
        os.environ.pop(key, None)
    os.environ["FEISHU_APP_ID"] = "cli_test"
    os.environ["FEISHU_APP_SECRET"] = "secret"
    os.environ.update(env)
    try:
        return build_settings(env_path="/nonexistent/.env")
    finally:
        for key in _ENV_KEYS:
            os.environ.pop(key, None)
        for key, value in saved.items():
            if value is not None:
                os.environ[key] = value


def test_eka_defaults():
    settings = _settings(GATEWAY_BACKEND="eka")
    assert settings.backend.kind == "eka"
    assert settings.backend.eka_base_url == "http://127.0.0.1:8001"
    assert settings.backend.eka_timeout == 300.0
    assert settings.backend.eka_mode == "knowledge"
    assert settings.backend.eka_knowledge_dataset_ids == []


def test_eka_values_are_parsed():
    settings = _settings(
        GATEWAY_BACKEND="eka",
        EKA_BASE_URL="http://10.0.0.5:8001/",
        EKA_TIMEOUT="120",
        EKA_MODE="knowledge",
        EKA_KNOWLEDGE_DATASET_IDS="ds-1, ds-2",
    )
    assert settings.backend.eka_base_url == "http://10.0.0.5:8001"
    assert settings.backend.eka_timeout == 120.0
    assert settings.backend.eka_knowledge_dataset_ids == ["ds-1", "ds-2"]


def test_eka_disables_local_irrelevant_shortcut_by_default():
    """意图判定交给 EKA——网关本地不再短路。"""
    assert _settings(GATEWAY_BACKEND="eka").render.irrelevant_shortcut is False


def test_other_backends_keep_irrelevant_shortcut_enabled():
    assert _settings(GATEWAY_BACKEND="nanzi").render.irrelevant_shortcut is True


def test_explicit_env_overrides_eka_default():
    settings = _settings(GATEWAY_BACKEND="eka", IRRELEVANT_SHORTCUT="1")
    assert settings.render.irrelevant_shortcut is True


def test_empty_irrelevant_shortcut_counts_as_unset():
    """.env 里留空 = 未设置，不能把 nanzi 的短路也关掉。"""
    assert _settings(GATEWAY_BACKEND="nanzi", IRRELEVANT_SHORTCUT="").render.irrelevant_shortcut is True
    assert _settings(GATEWAY_BACKEND="eka", IRRELEVANT_SHORTCUT="").render.irrelevant_shortcut is False


def test_invalid_eka_mode_exits():
    try:
        _settings(GATEWAY_BACKEND="eka", EKA_MODE="chat")
    except SystemExit:
        return
    raise AssertionError("非法的 EKA_MODE 应当 SystemExit")


def test_eka_data_mode_exits():
    """查数据（ChatBI）链路本期没接——不能让它跑出「未检索到」这种误导答案。"""
    try:
        _settings(GATEWAY_BACKEND="eka", EKA_MODE="data")
    except SystemExit:
        return
    raise AssertionError("EKA_MODE=data 应当 SystemExit（查数据链路未接入）")


def _run_all() -> int:
    failures = []
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            try:
                func()
                print(f"  ✅ {name}")
            except AssertionError as exc:
                failures.append((name, exc))
                print(f"  ❌ {name}: {exc}")
    print()
    if failures:
        print(f"❌ {len(failures)} 个用例失败")
        return 1
    print("✅ 全部用例通过")
    return 0


if __name__ == "__main__":
    sys.exit(_run_all())
