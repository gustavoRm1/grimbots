"""Abertura do Atendimento IA no evento /start (lead novo e reengajamento)."""
import sys
import types
from contextlib import contextmanager
from unittest.mock import Mock, patch

from internal_logic.services.atendimento_ia_service import (
    AtendimentoIAConfig,
    AtendimentoIAError,
)
from internal_logic.services import atendimento_ia_flow as flow
from internal_logic.services import start_command_handler as start_handler


def _cfg():
    return AtendimentoIAConfig(
        base_url='https://ia.example.com', bot_id='aninha', api_key='k'
    )


def _manager():
    m = Mock()
    m.messenger = Mock()
    m.user_id = 1
    return m


def _message():
    return {
        'message_id': 42,
        'text': '/start abc123',
        'from': {'id': 123, 'first_name': 'João', 'username': 'joao'},
    }


class _FakeRedis:
    """Redis mínimo para o dedupe (SET NX EX + DEL)."""

    def __init__(self):
        self.data = {}
        self.deleted = []

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    def delete(self, key):
        self.data.pop(key, None)
        self.deleted.append(key)
        return 1


def _fake_tasks(queue):
    mod = types.ModuleType('tasks_async')
    mod.task_queue = queue
    mod.process_start_ai_async = lambda *a, **k: 'sent'
    return mod


def test_handle_start_manda_texto_especial_e_entrega_bubbles():
    manager = _manager()
    payload = {'bubbles': ['oi, eu sou a Aninha'], 'delays': [0.0]}

    with patch.object(flow, 'runtime_config', return_value=_cfg()), \
         patch.object(flow, 'reply', return_value=payload) as reply_mock, \
         patch.object(flow, 'render_reply', return_value=None) as render_mock, \
         patch.object(flow, 'consume_reset') as reset_mock:
        result = flow.handle_start(manager, 7, 'token', {}, 999, _message())

    assert result['processed'] is True
    assert result['engine'] == 'atendimento_ia'
    reply_mock.assert_called_once_with(_cfg(), 999, '/start', 'João', 'joao', False)
    reset_mock.assert_not_called()
    render_mock.assert_called_once()


def test_handle_start_enfileira_retry_no_timeout_sem_entregar():
    manager = _manager()

    with patch.object(flow, 'runtime_config', return_value=_cfg()), \
         patch.object(flow, 'reply', side_effect=AtendimentoIAError('timeout')), \
         patch.object(flow, 'enqueue_pending', return_value={'seq': 1}) as enqueue, \
         patch.object(flow, 'render_reply') as render_mock:
        result = flow.handle_start(manager, 7, 'token', {}, 999, _message())

    assert result == {'processed': True, 'engine': 'atendimento_ia', 'queued': True}
    render_mock.assert_not_called()
    assert enqueue.call_args.args == (7, 999)
    assert enqueue.call_args.kwargs['text'] == '/start'


def test_handle_start_erro_de_contrato_nao_entrega_nem_enfileira():
    manager = _manager()

    with patch.object(flow, 'runtime_config', return_value=_cfg()), \
         patch.object(flow, 'reply', side_effect=AtendimentoIAError('http_400')), \
         patch.object(flow, 'enqueue_pending') as enqueue, \
         patch.object(flow, 'render_reply') as render_mock:
        result = flow.handle_start(manager, 7, 'token', {}, 999, _message())

    assert result['processed'] is True
    assert result.get('queued') is None
    enqueue.assert_not_called()
    render_mock.assert_not_called()
    manager.send_telegram_message.assert_not_called()


def test_enqueue_ai_start_agenda_job_uma_vez():
    redis = _FakeRedis()
    queue = Mock()

    with patch.object(start_handler, '_ai_start_config', return_value=object()), \
         patch.object(start_handler, 'get_redis_connection', return_value=redis), \
         patch.dict(sys.modules, {'tasks_async': _fake_tasks(queue)}):
        status = start_handler._enqueue_ai_start(
            _manager(), 136, 'token', {}, 555, _message()
        )

    assert status == 'queued'
    assert 'ai:start:136:555' in redis.data
    queue.enqueue.assert_called_once()
    kwargs = queue.enqueue.call_args.kwargs
    assert kwargs['bot_id'] == 136
    assert kwargs['chat_id'] == 555
    assert kwargs['message']['text'] == '/start abc123'


def test_enqueue_ai_start_ignora_start_repetido_na_janela():
    redis = _FakeRedis()
    queue = Mock()

    with patch.object(start_handler, '_ai_start_config', return_value=object()), \
         patch.object(start_handler, 'get_redis_connection', return_value=redis), \
         patch.dict(sys.modules, {'tasks_async': _fake_tasks(queue)}):
        primeiro = start_handler._enqueue_ai_start(
            _manager(), 136, 'token', {}, 555, _message()
        )
        segundo = start_handler._enqueue_ai_start(
            _manager(), 136, 'token', {}, 555, _message()
        )

    assert primeiro == 'queued'
    assert segundo == 'skipped'
    queue.enqueue.assert_called_once()


def test_enqueue_ai_start_entrega_inline_sem_fila():
    redis = _FakeRedis()
    app = Mock()

    @contextmanager
    def app_context():
        yield

    app.app_context = app_context

    with patch.object(start_handler, '_ai_start_config', return_value=object()), \
         patch.object(start_handler, 'get_redis_connection', return_value=redis), \
         patch.dict(sys.modules, {'tasks_async': _fake_tasks(None)}), \
         patch('flask.has_app_context', return_value=False), \
         patch('flask.current_app', app), \
         patch.object(flow, 'handle_start') as handle_start:
        status = start_handler._enqueue_ai_start(
            _manager(), 136, 'token', {}, 555, _message()
        )

    assert status == 'queued'
    handle_start.assert_called_once()


def test_ai_start_config_desliga_quando_nao_da_para_ler():
    with patch.object(flow, 'runtime_config', side_effect=RuntimeError('sem app')):
        assert start_handler._ai_start_config(136) is None


def test_process_start_ai_async_monta_bridge_e_chama_handle_start():
    import tasks_async

    bot = Mock(token='tok', user_id=9)
    bot.config = Mock()
    bot.config.to_dict.return_value = {'ai_enabled': True}
    manager = Mock()
    manager_cls = Mock(return_value=manager)

    app = Mock()

    @contextmanager
    def app_context():
        yield

    app.app_context = app_context

    fake_bot_manager = types.ModuleType('bot_manager')
    fake_bot_manager.BotManager = manager_cls

    with patch.object(tasks_async, '_get_rq_app', return_value=app), \
         patch.object(tasks_async, 'db') as db_mock, \
         patch.dict(sys.modules, {'bot_manager': fake_bot_manager}), \
         patch.object(flow, 'handle_start', return_value={'processed': True}) as handle_start:
        db_mock.session.get.return_value = bot
        result = tasks_async.process_start_ai_async(1, 136, 'token', 555, _message())

    assert result == 'sent'
    manager_cls.assert_called_once()
    assert manager_cls.call_args.kwargs['user_id'] == 1
    args = handle_start.call_args.args
    assert args[0] is manager
    assert args[1] == 136
    assert args[2] == 'tok'
    assert args[4] == 555


# ---------------------------------------------------------------------------
# Flow Engine: /start do bot com fluxo ativo (caminho real de produção)
# ---------------------------------------------------------------------------
from internal_logic.services.flow_engine_router_v8 import MessageRouterV8
from internal_logic.services import atendimento_ia_keepalive as keepalive


def _router():
    manager = Mock()
    return manager, MessageRouterV8(manager)


def test_flow_engine_start_abre_ia_e_nao_executa_o_fluxo():
    manager, router = _router()

    with patch(
        'internal_logic.services.start_command_handler.enqueue_ai_start',
        return_value='queued',
    ) as enqueue:
        result = router._process_via_flow_engine(
            136, 'tok', {}, 555, '555', _message(), 'start', None,
        )

    assert result == {
        'processed': True, 'engine': 'atendimento_ia', 'action': 'ai_start',
    }
    enqueue.assert_called_once()
    assert enqueue.call_args.args[1] == 136
    manager._execute_flow.assert_not_called()


def test_flow_engine_start_mantem_fluxo_quando_ia_esta_desligada():
    manager, router = _router()

    with patch(
        'internal_logic.services.start_command_handler.enqueue_ai_start',
        return_value='off',
    ):
        result = router._process_via_flow_engine(
            45, 'tok', {}, 555, '555', _message(), 'start', None,
        )

    assert result['action'] == 'flow_restarted'
    manager._execute_flow.assert_called_once()


def test_flow_engine_start_cai_no_fluxo_quando_enfileiramento_falha():
    manager, router = _router()

    with patch(
        'internal_logic.services.start_command_handler.enqueue_ai_start',
        side_effect=RuntimeError('redis fora'),
    ):
        result = router._process_via_flow_engine(
            136, 'tok', {}, 555, '555', _message(), 'start', None,
        )

    assert result['action'] == 'flow_restarted'
    manager._execute_flow.assert_called_once()


# ---------------------------------------------------------------------------
# Keep-alive da conexão com a API de IA
# ---------------------------------------------------------------------------
def test_keepalive_ping_ok_quando_health_responde():
    with patch.object(flow, 'runtime_config', return_value=_cfg()), \
         patch(
             'internal_logic.services.atendimento_ia_service.health',
             return_value={
                 'status': 'ok', 'llm_writes': True, 'fila_llm': 0, 'model': 'x',
             },
         ):
        state = keepalive.ping_bot(136)

    assert state['ok'] is True
    assert state['status'] == 'ok'
    assert state['llm_writes'] is True


def test_keepalive_ping_marca_fora_quando_health_falha():
    with patch.object(flow, 'runtime_config', return_value=_cfg()), \
         patch(
             'internal_logic.services.atendimento_ia_service.health',
             side_effect=RuntimeError('tunel caido'),
         ):
        state = keepalive.ping_bot(136)

    assert state['ok'] is False
    assert 'tunel caido' in state['error']


def test_keepalive_ping_sem_config_nao_chama_api():
    with patch.object(flow, 'runtime_config', return_value=None), \
         patch('internal_logic.services.atendimento_ia_service.health') as health_mock:
        state = keepalive.ping_bot(9)

    assert state['status'] == 'disabled'
    health_mock.assert_not_called()


def test_cliente_reutiliza_a_mesma_sessao_http():
    from internal_logic.services import atendimento_ia_service as svc

    assert svc._http() is svc._http()


def test_enqueue_ai_start_devolve_off_quando_ia_desligada():
    """Bot sem IA não pode enfileirar nada: o fluxo tradicional precisa rodar."""
    from internal_logic.services import start_command_handler as sch

    manager = Mock()
    with patch.object(sch, '_ai_start_config', return_value=None), \
         patch.object(sch, 'get_redis_connection') as redis_mock, \
         patch('tasks_async.task_queue') as queue_mock:
        status = sch._enqueue_ai_start(manager, 45, 'tok', {}, 555, _message())

    assert status == 'off'
    redis_mock.assert_not_called()
    queue_mock.enqueue.assert_not_called()
