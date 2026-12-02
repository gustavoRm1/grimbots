"""Roteamento de texto/callback para o Atendimento IA com fallback ao fluxo normal."""
import json
from unittest.mock import Mock, patch

from internal_logic.services.atendimento_ia_service import (
    AtendimentoIAConfig,
    AtendimentoIAError,
)
from internal_logic.services import atendimento_ia_flow as flow


def _cfg():
    return AtendimentoIAConfig(
        base_url='https://ia.example.com', bot_id='bot-1', api_key='k'
    )


def _manager():
    m = Mock()
    m.messenger = Mock()
    m._generate_pix_payment.return_value = {'pix_code': 'copia', 'payment_id': 'p1'}
    return m


def _message(text='oi', user_id=123):
    return {
        'text': text,
        'from': {'id': user_id, 'first_name': 'João', 'username': 'joao'},
    }


def test_handle_text_falls_back_when_service_disabled():
    manager = _manager()
    fallback = Mock(return_value={'processed': True, 'engine': 'flow'})
    with patch.object(flow, 'runtime_config', return_value=None), \
         patch.object(flow, 'reply') as reply_mock:
        result = flow.handle_text(manager, 7, 'token', {}, 999, _message(), fallback)

    assert result == {'processed': True, 'engine': 'flow'}
    fallback.assert_called_once()
    reply_mock.assert_not_called()


def test_handle_text_calls_reply_and_renders_payload():
    manager = _manager()
    payload = {'bubbles': ['oi'], 'delays': [0.0]}
    fallback = Mock()
    action = {'offer_id': 'vit', 'title': 'Vitalício', 'amount_cents': 2490}
    with patch.object(flow, 'runtime_config', return_value=_cfg()), \
         patch.object(flow, 'reply', return_value=payload) as reply_mock, \
         patch.object(flow, 'render_reply', return_value=None) as render_mock, \
         patch.object(flow, 'consume_reset', return_value=True):
        result = flow.handle_text(manager, 7, 'token', {}, 999, _message('quanto?'), fallback)

    assert result['engine'] == 'atendimento_ia'
    assert result['processed'] is True
    assert result['checkout'] is None
    fallback.assert_not_called()
    reply_mock.assert_called_once_with(
        _cfg(), 999, 'quanto?', 'João', 'joao', True
    )
    render_mock.assert_called_once()
    assert action['amount_cents'] == 2490


def test_handle_text_queues_retry_on_timeout_without_fallback():
    manager = _manager()
    fallback = Mock(return_value={'processed': True, 'engine': 'flow'})
    with patch.object(flow, 'runtime_config', return_value=_cfg()), \
         patch.object(flow, 'reply', side_effect=AtendimentoIAError('timeout')), \
         patch.object(flow, 'enqueue_pending', return_value={'seq': 1}) as enqueue, \
         patch.object(flow, 'render_reply') as render_mock, \
         patch.object(flow, 'consume_reset', return_value=False):
        result = flow.handle_text(manager, 7, 'token', {}, 999, _message(), fallback)

    assert result == {'processed': True, 'engine': 'atendimento_ia', 'queued': True}
    fallback.assert_not_called()
    render_mock.assert_not_called()
    manager.send_telegram_message.assert_not_called()
    assert enqueue.call_args.args == (7, 999)
    assert enqueue.call_args.kwargs['text'] == 'oi'


def test_handle_text_creates_pix_with_exact_amount_from_api():
    manager = _manager()
    payload = {
        'bubbles': ['gerando pix'],
        'buttons': [{'text': '😈 Vitalício', 'action': 'buy:vit', 'offer_id': 'vit', 'amount': 2490}],
        'action': {'type': 'start_checkout', 'offer_id': 'vit', 'title': 'Plano Vitalício', 'amount': 2490},
    }
    action = {'offer_id': 'vit', 'title': 'Plano Vitalício', 'amount_cents': 2490}
    fallback = Mock()
    with patch.object(flow, 'runtime_config', return_value=_cfg()), \
         patch.object(flow, 'reply', return_value=payload), \
         patch.object(flow, 'render_reply', return_value=action), \
         patch.object(flow, 'consume_reset', return_value=False), \
         patch.object(flow, '_attach_ai_to_payment') as attach:
        result = flow.handle_text(manager, 7, 'token', {}, 999, _message(), fallback)

    assert result['checkout'] == {'offer_id': 'vit', 'amount_cents': 2490}
    kwargs = manager._generate_pix_payment.call_args.kwargs
    assert kwargs['amount'] == 24.90
    assert kwargs['description'] == 'Plano Vitalício'
    assert kwargs['button_config']['offer_id'] == 'vit'
    attach.assert_called_once_with('p1', 'vit', 2490)
    assert manager.send_telegram_message.call_count >= 1


def test_handle_text_opt_out_notifies_and_does_not_call_ai():
    manager = _manager()
    fallback = Mock()
    with patch.object(flow, 'runtime_config', return_value=_cfg()), \
         patch.object(flow, 'notify_event') as notify, \
         patch.object(flow, 'reply') as reply_mock:
        result = flow.handle_text(manager, 7, 'token', {}, 999, _message('pare, não quero mais'), fallback)

    assert result['event'] == 'opted_out'
    notify.assert_called_once_with(_cfg(), 999, 'opted_out')
    reply_mock.assert_not_called()
    fallback.assert_not_called()


def test_handle_callback_uses_button_text_and_ignores_unknown_callbacks():
    manager = _manager()
    callback = {'id': 'cb1', 'data': 'buy:vit', 'from': {'id': 123, 'first_name': 'João', 'username': 'joao'}}
    info = {'text': '😈 Vitalício • R$ 24,90', 'action': 'buy:vit', 'offer_id': 'vit', 'amount': 2490}
    with patch.object(flow, 'runtime_config', return_value=_cfg()), \
         patch.object(flow, 'pop_button_data', return_value=info), \
         patch.object(flow, 'handle_text', return_value={'processed': True}) as handle:
        assert flow.handle_callback(manager, 7, 'token', {}, 999, callback, Mock()) is True

    assert handle.call_args.args[5] == _message('😈 Vitalício • R$ 24,90')
    assert handle.call_args.kwargs['button_info'] == info
    manager.messenger.answer_callback_query.assert_called_once_with('token', 'cb1')

    with patch.object(flow, 'runtime_config', return_value=_cfg()), \
         patch.object(flow, 'pop_button_data', return_value=None):
        assert flow.handle_callback(manager, 7, 'token', {}, 999, callback, Mock()) is False


def test_handle_text_uses_button_amount_when_api_omits_action():
    manager = _manager()
    payload = {'bubbles': ['gerando pix'], 'delays': [0.0], 'action': None}
    info = {'text': '🔥 Vitalício • R$ 24,90', 'action': 'buy:vit', 'offer_id': 'vit', 'amount': 2490}
    text = info['text']
    with patch.object(flow, 'runtime_config', return_value=_cfg()), \
         patch.object(flow, 'reply', return_value=payload), \
         patch.object(flow, 'render_reply', return_value=None), \
         patch.object(flow, 'consume_reset', return_value=False), \
         patch.object(flow, '_attach_ai_to_payment'):
        result = flow.handle_text(
            manager, 7, 'token', {}, 999, _message(text), Mock(),
            text_override=text, button_info=info,
        )

    assert result['checkout'] == {'offer_id': 'vit', 'amount_cents': 2490}
    assert manager._generate_pix_payment.call_args.kwargs['amount'] == 24.90


def test_send_buttons_uses_one_row_per_button_and_bubble_text():
    manager = _manager()
    buttons = [
        {'text': '🔥 Vitalício • R$ 24,90', 'action': 'buy:vit'},
        {'text': '😈 3 meses • R$ 16,99', 'action': 'buy:m3'},
    ]
    with patch.object(flow, 'remember_buttons'):
        flow._send_buttons(manager, 'tok', 999, 7, buttons, 'veja as opções')

    kwargs = manager.send_telegram_message.call_args.kwargs
    assert kwargs['buttons'] == [
        [{'text': '🔥 Vitalício • R$ 24,90', 'callback_data': 'buy:vit'}],
        [{'text': '😈 3 meses • R$ 16,99', 'callback_data': 'buy:m3'}],
    ]
    assert kwargs['message'] == 'veja as opções'


def test_remember_buttons_stores_offer_amount_and_reads_legacy_text():
    conn = Mock()
    with patch.object(flow, '_redis', return_value=conn):
        flow.remember_buttons(7, 999, [{
            'text': 'Vitalício', 'action': 'buy:vit', 'offer_id': 'vit', 'amount': 2490,
        }])
        mapping = conn.hset.call_args.kwargs['mapping']
        assert json.loads(mapping['buy:vit']) == {
            'text': 'Vitalício', 'action': 'buy:vit', 'offer_id': 'vit', 'amount': 2490,
        }
        conn.hget.return_value = 'Vitalício'.encode('utf-8')
        assert flow.pop_button_text(7, 999, 'buy:vit') == 'Vitalício'


def test_should_skip_legacy_ai_step_only_when_service_is_active():
    with patch.object(flow, 'runtime_config', return_value=_cfg()):
        assert flow.should_skip_ai_step(7, {'type': 'ai'}) is True
        assert flow.should_skip_ai_step(7, {'type': 'content'}) is False
    with patch.object(flow, 'runtime_config', return_value=None):
        assert flow.should_skip_ai_step(7, {'type': 'ai'}) is False


def _payment(**overrides):
    values = {
        'bot_id': 7, 'customer_user_id': '123', 'amount': 24.9,
        'ai_offer_id': 'vit', 'ai_amount_cents': 2490,
        'ai_purchase_reported': False,
    }
    values.update(overrides)
    return Mock(**values)


def test_notify_purchase_uses_exact_cents_and_marks_reported():
    payment = _payment()
    with patch.object(flow, 'runtime_config', return_value=_cfg()), \
         patch.object(flow, 'notify_event', return_value=True) as notify, \
         patch.object(flow, '_mark_purchase_reported') as mark:
        assert flow.notify_purchase_from_payment(payment) is True

    notify.assert_called_once_with(_cfg(), 123, 'purchase', 'vit', 2490)
    mark.assert_called_once_with(payment)


def test_notify_purchase_skips_duplicates_and_non_ai_payments():
    payment = _payment(ai_purchase_reported=True)
    with patch.object(flow, 'runtime_config') as runtime, \
         patch.object(flow, 'notify_event') as notify:
        assert flow.notify_purchase_from_payment(payment) is False
    runtime.assert_not_called()
    notify.assert_not_called()

    payment = _payment(ai_offer_id=None)
    with patch.object(flow, 'runtime_config') as runtime:
        assert flow.notify_purchase_from_payment(payment) is False
    runtime.assert_not_called()


def test_notify_blocked_dedupes_per_chat_and_is_best_effort():
    conn = Mock()
    conn.get.return_value = None
    conn.setex.side_effect = lambda key, ttl, value: setattr(conn, 'get', Mock(return_value=b'1'))
    with patch.object(flow, '_redis', return_value=conn), \
         patch.object(flow, 'runtime_config', return_value=_cfg()), \
         patch.object(flow, 'notify_event', return_value=True) as notify:
        assert flow.notify_blocked(7, 999) is True
        conn.setex.assert_called_once()
        assert flow.notify_blocked(7, 999) is False

    notify.assert_called_once_with(_cfg(), 999, 'blocked')

    with patch.object(flow, '_redis', side_effect=RuntimeError('redis down')):
        assert flow.notify_blocked(7, 999) is False


def test_send_telegram_message_notifies_blocked_when_telegram_forbids():
    from bot_manager import BotManager

    manager = Mock()
    manager.messenger.send_message_with_media.return_value = False
    manager.messenger.last_send_error = {
        'status_code': 403, 'error_code': 403,
        'description': 'Forbidden: bot was blocked by the user',
    }
    with patch.object(flow, 'notify_blocked') as notify:
        assert BotManager.send_telegram_message(
            manager, 'tok', '999', 'oi', bot_id=7
        ) is False

    notify.assert_called_once_with(7, '999')


def test_opt_out_requires_whole_words():
    assert flow.is_opt_out('pare') is True
    assert flow.is_opt_out('Não quero mais') is True
    assert flow.is_opt_out('/stop') is True
    assert flow.is_opt_out('compare o preço, por favor') is False
    assert flow.is_opt_out('preparar um pedido') is False


def test_failed_reply_with_contract_error_falls_back_and_keeps_reset():
    manager = _manager()
    with patch.object(flow, 'runtime_config', return_value=_cfg()), \
         patch.object(flow, 'reply', side_effect=AtendimentoIAError('http_400')), \
         patch.object(flow, 'enqueue_pending') as enqueue, \
         patch.object(flow, 'consume_reset', return_value=True), \
         patch.object(flow, 'mark_reset') as mark, \
         patch.object(flow, 'render_reply') as render:
        result = flow.handle_text(
            manager, 7, 'token', {}, 999, _message(),
            lambda: {'engine': 'flow'},
        )

    assert result['engine'] == 'flow'
    enqueue.assert_not_called()
    mark.assert_called_once_with(7, 999)
    render.assert_not_called()


def test_failed_reply_falls_back_when_retry_queue_is_unavailable():
    manager = _manager()
    with patch.object(flow, 'runtime_config', return_value=_cfg()), \
         patch.object(flow, 'reply', side_effect=AtendimentoIAError('network_error')), \
         patch.object(flow, 'enqueue_pending', return_value=None), \
         patch.object(flow, 'consume_reset', return_value=True), \
         patch.object(flow, 'mark_reset') as mark:
        result = flow.handle_text(
            manager, 7, 'token', {}, 999, _message(),
            lambda: {'engine': 'flow'},
        )

    assert result['engine'] == 'flow'
    mark.assert_called_once_with(7, 999)


def test_fallback_result_is_normalized_to_avoid_double_processing():
    manager = _manager()
    fallback = Mock(return_value=None)
    with patch.object(flow, 'runtime_config', return_value=None):
        result = flow.handle_text(manager, 7, 'token', {}, 999, _message(), fallback)

    assert result['processed'] is True
    assert result['engine'] == 'flow'
    fallback.assert_called_once()
