"""Isolated AstrBotConfig smoke check; run only from an ephemeral /tmp/k1_verify_*/ folder.

Never loads the live plugin or its config. Inputs are only this folder's own schema,
server/plugin_config.py, server/paths.py and disposable config and switch files.
"""
import json
import os
from dataclasses import asdict
import sys
from pathlib import Path

root = Path(__file__).resolve().parent
assert root.as_posix().startswith('/tmp/k1_verify_'), root
assert (root / '_conf_schema.json').is_file()
assert (root / 'server' / 'plugin_config.py').is_file()
assert (root / 'server' / 'paths.py').is_file()
sys.path.insert(0, str(root))
from astrbot.core.config.astrbot_config import AstrBotConfig
from server import paths
from server.plugin_config import load_settings, migrate_legacy_switches

paths.plugin_root = root
schema = json.loads((root / '_conf_schema.json').read_text(encoding='utf-8'))
assert len(schema) == 9
expected = {key: item['default'] for key, item in schema.items()}
config_path = root / 'profile.json'
assert not config_path.exists()
first = AstrBotConfig(config_path=str(config_path), schema=schema)
assert first.first_deploy is True
assert dict(first) == expected
assert asdict(load_settings(first)) == expected
assert config_path.exists()
(root / 'data').mkdir(exist_ok=True)
for key, value in {'history_trim_enabled': b'on\n', 'history_trim_limit': b'6\n',
                   'tts_provider_id': b'mimo_tts_clone\n'}.items():
    path = root / 'data' / key
    path.write_bytes(value)
    os.chmod(path, 0o600)
assert migrate_legacy_switches(first)
assert (root / 'data' / '.config_migrated').is_file()
assert all((root / 'data' / key).is_file() for key in
           ('history_trim_enabled', 'history_trim_limit', 'tts_provider_id'))
assert first['history_trim_limit'] == 6
assert first['tts_provider_id'] == 'mimo_tts_clone'
second = AstrBotConfig(config_path=str(config_path), schema=schema)
assert not getattr(second, 'first_deploy', False)
assert second['history_trim_limit'] == 6
assert not migrate_legacy_switches(second)
second['history_trim_limit'] = 7
second.save_config()
third = AstrBotConfig(config_path=str(config_path), schema=schema)
assert third['history_trim_limit'] == 7
assert not migrate_legacy_switches(third)
assert load_settings(third).history_trim_limit == 7
third['max_sessions'] = True  # bool must not masquerade as int
third['tts_provider_id'] = 'unsupported'
third['llm_first_text_timeout_s'] = -1
settings = load_settings(third)
assert settings.max_sessions == expected['max_sessions']
assert settings.tts_provider_id == expected['tts_provider_id']
assert settings.llm_first_text_timeout_s == expected['llm_first_text_timeout_s']
assert settings.history_trim_limit == 7
assert asdict(load_settings(second)).keys() == expected.keys()
print('K1_ISOLATED_VERIFY_OK schema=9 first_deploy=1 persisted_migration=1 '
      'reconstruct=2 marker=1 preserve_admin=1 validation_fallback=3')
