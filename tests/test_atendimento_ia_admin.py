"""Helpers do painel: persistência segura e indicator de saúde do Atendimento IA."""
import os
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet

os.environ.setdefault('ENCRYPTION_KEY', Fernet.generate_key().decode())

from internal_logic.core.models import BotConfig  # noqa: E402
from internal_logic.services.atendimento_ia_service import (  # noqa: E402
    ai_health_payload,
    apply_config_fields,
    build_config,
)


def test_apply_config_fields_keeps_existing_key_when_masked_or_blank():
    config = BotConfig()
    config.ai_api_key = 'segredo-original'

    apply_config_fields(config, {
        'ai_enabled': True,
        'ai_base_url': 'https://ia.example.com',
        'ai_bot_id': 'bot-1',
        'ai_api_key': '••••••••',
    })
    assert config.ai_api_key == 'segredo-original'

    apply_config_fields(config, {'ai_api_key': ''})
    assert config.ai_api_key == 'segredo-original'


def test_apply_config_fields_replaces_key_when_new_value_sent():
    config = BotConfig()
    config.ai_api_key = 'antiga'
    apply_config_fields(config, {'ai_api_key': 'nova'})

    assert config.ai_api_key == 'nova'


def test_apply_config_fields_updates_toggle_and_endpoint():
    config = BotConfig()
    apply_config_fields(config, {
        'ai_enabled': True,
        'ai_base_url': 'https://ia.example.com/',
        'ai_bot_id': '  bot-1  ',
    })

    assert config.ai_enabled is True
    assert config.ai_base_url == 'https://ia.example.com/'
    assert config.ai_bot_id == 'bot-1'


def test_ai_health_payload_online():
    cfg = build_config({
        'ai_enabled': True, 'ai_base_url': 'https://ia.example.com',
        'ai_bot_id': 'b', 'ai_api_key': 'k',
    })
    with patch('internal_logic.services.atendimento_ia_service.health',
               return_value={'status': 'ok', 'model': 'gemma'}):
        payload = ai_health_payload(cfg)

    assert payload == {'online': True, 'status': 'ok', 'detail': 'gemma'}


def test_ai_health_payload_offline_does_not_raise():
    cfg = build_config({
        'ai_enabled': True, 'ai_base_url': 'https://ia.example.com',
        'ai_bot_id': 'b', 'ai_api_key': 'k',
    })
    with patch('internal_logic.services.atendimento_ia_service.health',
               side_effect=RuntimeError('fora do ar')):
        payload = ai_health_payload(cfg)

    assert payload['online'] is False
    assert 'fora do ar' in payload['detail']


def test_ai_health_payload_disabled():
    assert ai_health_payload(None) == {'online': False, 'status': 'disabled', 'detail': ''}
