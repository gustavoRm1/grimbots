"""Testes do cliente HTTP do Atendimento IA (contrato v1)."""
from unittest.mock import Mock, patch

import pytest
import requests

from internal_logic.services.atendimento_ia_service import (
    AtendimentoIAError,
    build_config,
    health,
    notify_event,
    reply,
    send_event,
)


def _config(**overrides):
    values = {
        'ai_enabled': True,
        'ai_base_url': 'https://ia.example.com/',
        'ai_bot_id': 'bot-1',
        'ai_api_key': 'secret-123',
    }
    values.update(overrides)
    return build_config(values)


def test_reply_posts_expected_payload_with_bearer_and_45s_timeout():
    cfg = _config()
    response = Mock(status_code=200)
    response.json.return_value = {'bubbles': ['oi'], 'delays': [0.0]}
    with patch('internal_logic.services.atendimento_ia_service.requests.post', return_value=response) as post:
        result = reply(cfg, 123, 'quanto custa?', 'João', 'joao', reset=True)

    assert result['bubbles'] == ['oi']
    post.assert_called_once_with(
        'https://ia.example.com/v1/reply',
        json={
            'bot_id': 'bot-1',
            'chat_id': 123,
            'text': 'quanto custa?',
            'first_name': 'João',
            'username': 'joao',
            'reset': True,
        },
        headers={'Authorization': 'Bearer secret-123', 'Content-Type': 'application/json'},
        timeout=45,
    )


def test_reply_raises_on_timeout():
    cfg = _config()
    with patch(
        'internal_logic.services.atendimento_ia_service.requests.post',
        side_effect=requests.exceptions.Timeout('timeout'),
    ):
        with pytest.raises(AtendimentoIAError) as exc:
            reply(cfg, 123, 'oi')

    assert exc.value.code == 'timeout'


def test_reply_raises_on_http_error_without_retry():
    cfg = _config()
    response = Mock(status_code=500, text='boom')
    with patch('internal_logic.services.atendimento_ia_service.requests.post', return_value=response) as post:
        with pytest.raises(AtendimentoIAError) as exc:
            reply(cfg, 123, 'oi')

    assert exc.value.code == 'http_500'
    assert post.call_count == 1


def test_reply_raises_on_invalid_json():
    cfg = _config()
    response = Mock(status_code=200)
    response.json.side_effect = ValueError('bad json')
    with patch('internal_logic.services.atendimento_ia_service.requests.post', return_value=response):
        with pytest.raises(AtendimentoIAError) as exc:
            reply(cfg, 123, 'oi')

    assert exc.value.code == 'invalid_json'


def test_reply_accepts_fallback_response_without_special_behavior():
    cfg = _config()
    payload = {'bubbles': ['roteiro'], 'delays': [], 'fallback': True}
    response = Mock(status_code=200)
    response.json.return_value = payload
    with patch('internal_logic.services.atendimento_ia_service.requests.post', return_value=response):
        assert reply(cfg, 123, 'oi') == payload


def test_send_event_uses_exact_amount_in_cents():
    cfg = _config()
    response = Mock(status_code=200)
    response.json.return_value = {}
    with patch('internal_logic.services.atendimento_ia_service.requests.post', return_value=response) as post:
        assert send_event(cfg, 123, 'purchase', 'vit', 2490) is True

    post.assert_called_once_with(
        'https://ia.example.com/v1/events',
        json={
            'bot_id': 'bot-1',
            'chat_id': 123,
            'event': 'purchase',
            'offer_id': 'vit',
            'amount': 2490,
        },
        headers={'Authorization': 'Bearer secret-123', 'Content-Type': 'application/json'},
        timeout=10,
    )


def test_send_event_omits_none_optional_fields():
    cfg = _config()
    response = Mock(status_code=200)
    response.json.return_value = {}
    with patch('internal_logic.services.atendimento_ia_service.requests.post', return_value=response) as post:
        send_event(cfg, 123, 'blocked')

    assert post.call_args.kwargs['json'] == {
        'bot_id': 'bot-1', 'chat_id': 123, 'event': 'blocked'
    }


def test_notify_event_never_raises():
    cfg = _config()
    with patch(
        'internal_logic.services.atendimento_ia_service.send_event',
        side_effect=RuntimeError('boom'),
    ):
        assert notify_event(cfg, 123, 'purchase') is False


def test_health_has_no_auth_header():
    cfg = _config()
    response = Mock(status_code=200)
    response.json.return_value = {'status': 'ok'}
    with patch('internal_logic.services.atendimento_ia_service.requests.get', return_value=response) as get:
        assert health(cfg) == {'status': 'ok'}

    get.assert_called_once_with(
        'https://ia.example.com/health', timeout=5, headers=None
    )


def test_build_config_disabled_when_toggle_off_or_fields_missing():
    assert build_config({'ai_enabled': False, 'ai_base_url': 'x', 'ai_bot_id': 'b', 'ai_api_key': 'k'}) is None
    assert build_config({'ai_enabled': True, 'ai_base_url': '', 'ai_bot_id': 'b', 'ai_api_key': 'k'}) is None
    assert build_config({'ai_enabled': True, 'ai_base_url': 'x', 'ai_bot_id': '', 'ai_api_key': 'k'}) is None
    assert build_config({'ai_enabled': True, 'ai_base_url': 'x', 'ai_bot_id': 'b', 'ai_api_key': ''}) is None


def test_reply_requires_config():
    with pytest.raises(AtendimentoIAError):
        reply(None, 1, 'oi')
