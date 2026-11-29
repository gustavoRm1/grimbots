"""Configuração de Atendimento IA: criptografia, máscara e campos do modelo."""
import importlib

import pytest
from cryptography.fernet import Fernet

import utils.encryption as encryption  # noqa: E402
from internal_logic.core.models import BotConfig, Payment  # noqa: E402
from internal_logic.services.atendimento_ia_service import build_config  # noqa: E402


@pytest.fixture
def fernet_enabled(monkeypatch):
    """Module pode ter sido importado sem chave por outro teste; recarrega com chave."""
    monkeypatch.setenv('ENCRYPTION_KEY', Fernet.generate_key().decode())
    importlib.reload(encryption)
    yield
    monkeypatch.undo()
    importlib.reload(encryption)


def test_ai_api_key_is_encrypted_at_rest_and_decrypted_on_read(fernet_enabled):
    config = BotConfig()
    config.ai_api_key = 'sk-segredo-123'

    assert config._ai_api_key != 'sk-segredo-123'
    assert config.ai_api_key == 'sk-segredo-123'

    config.ai_api_key = ''
    assert config.ai_api_key in (None, '')


def test_to_dict_masks_secret_and_exposes_toggle_fields(fernet_enabled):
    config = BotConfig()
    config.ai_enabled = True
    config.ai_base_url = 'https://ia.example.com'
    config.ai_bot_id = 'bot-1'
    config.ai_api_key = 'sk-segredo-123'
    config.id = 42

    data = config.to_dict()

    assert data['ai_enabled'] is True
    assert data['ai_base_url'] == 'https://ia.example.com'
    assert data['ai_bot_id'] == 'bot-1'
    assert 'sk-segredo-123' not in data['ai_api_key']
    assert data['ai_api_key'] == '••••••••'


def test_runtime_config_uses_decrypted_key(fernet_enabled):
    config = BotConfig(bot_id=7)
    config.ai_enabled = True
    config.ai_base_url = 'https://ia.example.com'
    config.ai_bot_id = 'bot-1'
    config.ai_api_key = 'sk-segredo-123'

    runtime = build_config({
        'ai_enabled': True,
        'ai_base_url': config.ai_base_url,
        'ai_bot_id': config.ai_bot_id,
        'ai_api_key': config.ai_api_key,
    })

    assert runtime is not None
    assert runtime.api_key == 'sk-segredo-123'


def test_payment_has_ai_tracking_columns():
    columns = Payment.__table__.columns

    assert 'ai_offer_id' in columns
    assert 'ai_amount_cents' in columns
    assert 'ai_purchase_reported' in columns
