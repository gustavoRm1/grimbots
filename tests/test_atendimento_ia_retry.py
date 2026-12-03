"""Fila de retry do /v1/reply: backoff, TTL, última mensagem por chat."""
import json
import sys
import time
from contextlib import contextmanager
from unittest.mock import Mock, patch

from internal_logic.services.atendimento_ia_service import AtendimentoIAError
from internal_logic.services import atendimento_ia_retry as retry


class FakeRedis:
    """Redis mínimo: hash por bot + contador de seq."""

    def __init__(self):
        self.hashes = {}
        self.seq = 0

    def hget(self, key, field):
        return self.hashes.get(key, {}).get(field)

    def hset(self, key, field, value):
        self.hashes.setdefault(key, {})[field] = value
        return 1

    def hdel(self, key, field):
        self.hashes.get(key, {}).pop(field, None)
        return 1

    def expire(self, key, ttl):
        return True

    def incr(self, key):
        self.seq += 1
        return self.seq


def _fake_app():
    app = Mock()

    @contextmanager
    def app_context():
        yield

    app.app_context = app_context
    return app


def _cfg():
    return Mock(base_url='https://ia.example.com', bot_id='bot-1', api_key='k')


def _bot():
    bot = Mock(token='tok', user_id=1, manually_disabled=False, is_active=True)
    return bot


def _record(seq=1, attempt=0, queued_at=None, reset=False):
    return {
        'seq': seq,
        'chat_id': '999',
        'queued_at': queued_at if queued_at is not None else time.time(),
        'attempt': attempt,
        'text': 'quanto custa?',
        'first_name': 'João',
        'username': 'joao',
        'reset': reset,
        'message': {'message_id': 11, 'from': {'id': 123}},
        'button_info': None,
    }


def test_backoff_cresce_e_estaciona_em_30_minutos():
    assert [retry.next_backoff(i) for i in range(3)] == [30, 60, 120]
    assert retry.next_backoff(6) == 1800
    assert retry.next_backoff(99) == 1800
    assert retry.QUEUE_TTL_SECONDS == 86400


def test_so_a_mensagem_mais_recente_do_chat_fica_na_fila():
    conn = FakeRedis()
    with patch.object(retry, '_redis', return_value=conn), \
         patch.object(retry, '_schedule', return_value=True):
        first = retry.enqueue_pending(7, 999, text='oi', message={'message_id': 1})
        second = retry.enqueue_pending(7, 999, text='quanto custa?', message={'message_id': 2})

    saved = retry._decode(conn.hget('ai:retry:pending:7', '999'))
    assert first['seq'] == 1 and second['seq'] == 2
    assert saved['seq'] == 2
    assert saved['text'] == 'quanto custa?'


def test_enqueue_falha_sem_redis_para_o_chamador_usar_o_fallback():
    with patch.object(retry, '_redis', return_value=None):
        assert retry.enqueue_pending(7, 999, text='oi') is None


def test_enqueue_nao_deixa_lixo_quando_nao_consegue_agendar():
    conn = FakeRedis()
    with patch.object(retry, '_redis', return_value=conn), \
         patch.object(retry, '_schedule', return_value=False):
        assert retry.enqueue_pending(7, 999, text='oi') is None

    assert conn.hget('ai:retry:pending:7', '999') is None


def test_run_retry_ignora_mensagem_superada_por_uma_mais_nova():
    conn = FakeRedis()
    conn.hset('ai:retry:pending:7', '999', json.dumps(_record(seq=5)))
    with patch.object(retry, '_redis', return_value=conn), \
         patch.object(retry, '_get_app', return_value=_fake_app()), \
         patch.object(retry, 'reply') as reply_mock:
        assert retry.run_retry(7, '999', 4) == 'superseded'

    reply_mock.assert_not_called()


def test_run_retry_reagenda_quando_health_ainda_esta_fora():
    conn = FakeRedis()
    conn.hset('ai:retry:pending:7', '999', json.dumps(_record(seq=1)))
    with patch.object(retry, '_redis', return_value=conn), \
         patch.object(retry, '_get_app', return_value=_fake_app()), \
         patch.object(retry, '_load_bot', return_value=_bot()), \
         patch('internal_logic.services.atendimento_ia_flow.runtime_config', return_value=_cfg()), \
         patch.object(retry, 'health', side_effect=AtendimentoIAError('http_503')), \
         patch.object(retry, '_schedule', return_value=True) as schedule, \
         patch.object(retry, 'reply') as reply_mock:
        assert retry.run_retry(7, '999', 1) == 'api_down'

    reply_mock.assert_not_called()
    schedule.assert_called_once()
    saved = retry._decode(conn.hget('ai:retry:pending:7', '999'))
    assert saved['attempt'] == 1
    assert retry.next_backoff(saved['attempt']) == 60


def test_run_retry_descarta_mensagem_com_mais_de_24h():
    conn = FakeRedis()
    conn.hset('ai:retry:pending:7', '999', json.dumps(_record(seq=1, queued_at=time.time() - 86401)))
    with patch.object(retry, '_redis', return_value=conn), \
         patch.object(retry, '_get_app', return_value=_fake_app()), \
         patch.object(retry, '_load_bot', return_value=_bot()), \
         patch.object(retry, 'reply') as reply_mock:
        assert retry.run_retry(7, '999', 1) == 'expired'

    reply_mock.assert_not_called()
    assert conn.hget('ai:retry:pending:7', '999') is None


def test_run_retry_entrega_e_limpa_a_pendencia():
    conn = FakeRedis()
    conn.hset('ai:retry:pending:7', '999', json.dumps(_record(seq=1)))
    payload = {'bubbles': ['custa 24,90'], 'delays': [0.0]}
    cfg = _cfg()
    with patch.object(retry, '_redis', return_value=conn), \
         patch.object(retry, '_get_app', return_value=_fake_app()), \
         patch.object(retry, '_load_bot', return_value=_bot()), \
         patch('internal_logic.services.atendimento_ia_flow.runtime_config', return_value=cfg), \
         patch.object(retry, 'health', return_value={'status': 'ok'}), \
         patch.object(retry, 'reply', return_value=payload) as reply_mock, \
         patch('bot_manager.BotManager', return_value=Mock()) as manager_cls, \
         patch('internal_logic.services.atendimento_ia_flow.deliver_reply') as deliver:
        assert retry.run_retry(7, '999', 1) == 'sent'

    # chat_id volta como inteiro: o payload do /v1/reply não muda.
    reply_mock.assert_called_once_with(cfg, 999, 'quanto custa?', 'João', 'joao', False)
    deliver.assert_called_once()
    assert deliver.call_args.args[0] is manager_cls.return_value
    assert conn.hget('ai:retry:pending:7', '999') is None


def test_run_retry_reagenda_em_falha_de_rede_no_reply():
    conn = FakeRedis()
    conn.hset('ai:retry:pending:7', '999', json.dumps(_record(seq=1)))
    with patch.object(retry, '_redis', return_value=conn), \
         patch.object(retry, '_get_app', return_value=_fake_app()), \
         patch.object(retry, '_load_bot', return_value=_bot()), \
         patch('internal_logic.services.atendimento_ia_flow.runtime_config', return_value=_cfg()), \
         patch.object(retry, 'health', return_value={'status': 'ok'}), \
         patch.object(retry, 'reply', side_effect=AtendimentoIAError('timeout')), \
         patch.object(retry, '_schedule', return_value=True) as schedule:
        assert retry.run_retry(7, '999', 1) == 'retry'

    schedule.assert_called_once()
    assert retry._decode(conn.hget('ai:retry:pending:7', '999'))['attempt'] == 1


def test_run_retry_descarta_falha_de_contrato():
    conn = FakeRedis()
    conn.hset('ai:retry:pending:7', '999', json.dumps(_record(seq=1)))
    with patch.object(retry, '_redis', return_value=conn), \
         patch.object(retry, '_get_app', return_value=_fake_app()), \
         patch.object(retry, '_load_bot', return_value=_bot()), \
         patch('internal_logic.services.atendimento_ia_flow.runtime_config', return_value=_cfg()), \
         patch.object(retry, 'health', return_value={'status': 'ok'}), \
         patch.object(retry, 'reply', side_effect=AtendimentoIAError('http_422')), \
         patch.object(retry, '_schedule') as schedule:
        assert retry.run_retry(7, '999', 1) == 'dropped'

    schedule.assert_not_called()
    assert conn.hget('ai:retry:pending:7', '999') is None


def test_run_retry_descarta_quando_a_ia_foi_desligada_no_bot():
    conn = FakeRedis()
    conn.hset('ai:retry:pending:7', '999', json.dumps(_record(seq=1)))
    with patch.object(retry, '_redis', return_value=conn), \
         patch.object(retry, '_get_app', return_value=_fake_app()), \
         patch('internal_logic.services.atendimento_ia_flow.runtime_config', return_value=None), \
         patch.object(retry, 'reply') as reply_mock:
        assert retry.run_retry(7, '999', 1) == 'not_configured'

    reply_mock.assert_not_called()
    assert conn.hget('ai:retry:pending:7', '999') is None


def test_schedule_usa_a_fila_com_scheduler():
    fake_queue = Mock()
    fake_tasks_async = Mock(marathon_queue=fake_queue)
    with patch.dict(sys.modules, {'tasks_async': fake_tasks_async}):
        assert retry._schedule(7, '999', _record(seq=1)) is True

    args = fake_queue.enqueue_in.call_args.args
    assert args[0] == retry.timedelta(seconds=30)
    assert args[1] is retry.run_retry
    assert args[2:] == (7, '999', 1)
