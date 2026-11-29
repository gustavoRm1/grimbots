"""Renderização da resposta do Atendimento IA e extração da ação de checkout."""
from unittest.mock import patch

from internal_logic.services.atendimento_ia_service import (
    AtendimentoIAConfig,
    extract_checkout_action,
    find_button_for_offer,
)
from internal_logic.services.atendimento_ia_render import render_reply


def _cfg():
    return AtendimentoIAConfig(
        base_url='https://ia.example.com', bot_id='bot-1', api_key='k'
    )


def test_render_reply_skips_buttons_when_checkout_starts():
    payload = {
        'bubbles': ['oi', 'vou te mostrar'],
        'delays': [0.4, 0.2],
        'media': [{'url': '/v1/media/foto.jpg', 'kind': 'photo'}],
        'buttons': [{'text': 'Vitalício', 'action': 'buy:vit', 'offer_id': 'vit', 'amount': 2490}],
        'action': {'type': 'start_checkout', 'offer_id': 'vit', 'title': 'Vitalício', 'amount': 2490},
        'reaction': '❤',
    }
    log = []
    with patch(
        'internal_logic.services.atendimento_ia_render.download_media',
        return_value=(b'bytes', 'foto.jpg'),
    ) as download:
        result = render_reply(
            payload, _cfg(),
            send_text=lambda text: log.append(('text', text)),
            send_media=lambda kind, data, name: log.append(('media', kind, data, name)),
            send_buttons=lambda *args: log.append(('buttons', args)),
            react=lambda emoji: log.append(('reaction', emoji)),
            typing=lambda: log.append(('typing',)),
            wait=lambda seconds: log.append(('wait', seconds)),
        )

    assert log[0] == ('wait', 0.4)
    assert ('text', 'oi') in log
    assert ('text', 'vou te mostrar') in log
    assert ('media', 'photo', b'bytes', 'foto.jpg') in log
    assert not any(item[0] == 'buttons' for item in log)
    assert log[-1] == ('reaction', '❤')
    assert result == {'offer_id': 'vit', 'title': 'Vitalício', 'amount_cents': 2490}
    download.assert_called_once_with(_cfg(), '/v1/media/foto.jpg')


def test_render_reply_attaches_buttons_to_last_bubble():
    payload = {
        'bubbles': ['oi', 'dá uma olhadinha nas opções ali embaixo'],
        'delays': [0.0, 0.0],
        'media': [],
        'buttons': [
            {'text': '🔥 Vitalício • R$ 24,90', 'action': 'buy:vit', 'offer_id': 'vit', 'amount': 2490},
            {'text': '😈 3 meses • R$ 16,99', 'action': 'buy:m3', 'offer_id': 'm3', 'amount': 1699},
        ],
    }
    log = []
    result = render_reply(
        payload, _cfg(),
        send_text=lambda text: log.append(('text', text)),
        send_media=lambda *args: None,
        send_buttons=lambda buttons, bubble=None: log.append(('buttons', buttons, bubble)),
        react=lambda emoji: None,
        typing=lambda: None,
        wait=lambda seconds: None,
    )

    assert log == [
        ('text', 'oi'),
        ('text', 'dá uma olhadinha nas opções ali embaixo'),
        ('buttons', payload['buttons'], 'dá uma olhadinha nas opções ali embaixo'),
    ]
    assert result is None


def test_render_reply_skips_failed_media_without_losing_text():
    payload = {
        'bubbles': ['oi'], 'delays': [0.0],
        'media': [{'url': '/v1/media/x.mp4', 'kind': 'video'}],
        'buttons': [], 'action': None, 'reaction': None,
    }
    log = []
    with patch(
        'internal_logic.services.atendimento_ia_render.download_media',
        side_effect=RuntimeError('offline'),
    ):
        result = render_reply(
            payload, _cfg(),
            send_text=lambda text: log.append(('text', text)),
            send_media=lambda *args: log.append(('media',)),
            send_buttons=lambda *args: None,
            react=lambda emoji: log.append(('reaction', emoji)),
            typing=lambda: None,
            wait=lambda seconds: None,
        )

    assert ('text', 'oi') in log
    assert ('media',) not in log
    assert result is None


def test_render_reply_ignores_reaction_failure():
    payload = {'bubbles': ['oi'], 'delays': [0.0], 'reaction': '🔥'}
    with patch('internal_logic.services.atendimento_ia_render.download_media'):
        render_reply(
            payload, _cfg(),
            send_text=lambda text: None,
            send_media=lambda *args: None,
            send_buttons=lambda *args: None,
            react=lambda emoji: (_ for _ in ()).throw(RuntimeError('telegram 400')),
            typing=lambda: None,
            wait=lambda seconds: None,
        )


def test_extract_checkout_action_requires_exact_cents():
    payload = {'action': {'type': 'start_checkout', 'offer_id': 'vit',
                          'title': 'Vitalício', 'amount': 2490}}
    assert extract_checkout_action(payload) == {
        'offer_id': 'vit', 'title': 'Vitalício', 'amount_cents': 2490,
    }

    assert extract_checkout_action({'action': None}) is None
    assert extract_checkout_action({'action': {'type': 'other'}}) is None
    assert extract_checkout_action({'action': {'type': 'start_checkout', 'amount': 0}}) is None
    assert extract_checkout_action({'action': {'type': 'start_checkout', 'amount': 2490}}) is None


def test_find_button_for_offer_returns_original_text():
    payload = {'buttons': [
        {'text': 'Mensal', 'action': 'buy:m1', 'offer_id': 'm1', 'amount': 990},
        {'text': '😈 Vitalício • R$ 24,90', 'action': 'buy:vit', 'offer_id': 'vit', 'amount': 2490},
    ]}
    assert find_button_for_offer(payload, 'vit') == {
        'text': '😈 Vitalício • R$ 24,90',
        'action': 'buy:vit',
        'offer_id': 'vit',
        'amount': 2490,
    }
    assert find_button_for_offer(payload, 'm3') is None
