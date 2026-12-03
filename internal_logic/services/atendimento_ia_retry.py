"""Fila de retry do POST /v1/reply do Atendimento IA.

Quando a API externa fica fora do ar (timeout, erro de conexão ou HTTP 5xx), a
mensagem do lead não é descartada: a mais recente de cada chat fica numa fila
no Redis por até 24 h e volta a ser tentada com backoff crescente. Antes de
cada tentativa consultamos o /health — se a API ainda não voltou, a mensagem
continua na fila sem gastar o timeout de 45 s.

Regras do contrato com o time da IA (inalterado):
- a resposta continua saindo do mesmo POST /v1/reply;
- se o mesmo chat mandou várias mensagens durante a queda, só a mais recente
  é retentada (gravação por chat sobrescreve a anterior);
- mensagem com mais de 24 h na fila é descartada sem reengajamento.

O job roda no worker RQ da fila ``marathon`` — a única com --with-scheduler
em produção — e entrega a resposta pelo render normal do atendimento IA.
Se outra fila passar a ter scheduler, trocar ``REPLY_QUEUE_NAME`` aqui.
"""
import json
import logging
import time
from datetime import timedelta
from typing import Any, Dict, Optional

from internal_logic.services.atendimento_ia_service import (
    AtendimentoIAConfig,
    health,
    is_retryable_error,
    reply,
)

logger = logging.getLogger(__name__)

# Tempo máximo na fila: mais velho que isso é descartado (sem reengajamento).
QUEUE_TTL_SECONDS = 24 * 60 * 60

# Backoff em segundos: cobre a queda curta e depois espaça até 30 min.
BACKOFF_SECONDS = (30, 60, 120, 300, 600, 1200, 1800)

REPLY_QUEUE_NAME = 'marathon'
PENDING_KEY = 'ai:retry:pending:{bot_id}'
SEQ_KEY = 'ai:retry:seq'

_app = None


def _redis():
    try:
        from internal_logic.core.redis_manager import get_redis_connection
        return get_redis_connection()
    except Exception:
        return None


def _get_app():
    """App Flask por processo do worker (mesmo padrão das outras tasks RQ)."""
    global _app
    if _app is None:
        from internal_logic.core.extensions import create_app
        _app = create_app(skip_sync_thread=True)
    return _app


def _pending_key(bot_id) -> str:
    return PENDING_KEY.format(bot_id=bot_id)


def next_backoff(attempt: int) -> int:
    """Delay da próxima tentativa (attempt = número de falhas já registradas)."""
    index = max(0, min(int(attempt or 0), len(BACKOFF_SECONDS) - 1))
    return BACKOFF_SECONDS[index]


def _decode(raw) -> Optional[Dict[str, Any]]:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode('utf-8', 'replace')
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _slim_message(message) -> Dict[str, Any]:
    """Guarda só o que o render/checkout usa depois (from + message_id)."""
    message = message or {}
    user = message.get('from') or {}
    return {
        'message_id': message.get('message_id'),
        'from': {
            'id': user.get('id'),
            'first_name': user.get('first_name'),
            'last_name': user.get('last_name'),
            'username': user.get('username'),
        },
    }


def load_pending(bot_id, chat_id) -> Optional[Dict[str, Any]]:
    conn = _redis()
    if not conn:
        return None
    try:
        return _decode(conn.hget(_pending_key(bot_id), str(chat_id)))
    except Exception as exc:
        logger.warning(f'⚠️ [Atendimento IA] falha ao ler fila de retry: {exc}')
        return None


def save_pending(bot_id, chat_id, record: Dict[str, Any]) -> bool:
    conn = _redis()
    if not conn:
        return False
    try:
        key = _pending_key(bot_id)
        conn.hset(key, str(chat_id), json.dumps(record, ensure_ascii=False))
        conn.expire(key, QUEUE_TTL_SECONDS + 3600)
        return True
    except Exception as exc:
        logger.warning(f'⚠️ [Atendimento IA] falha ao gravar fila de retry: {exc}')
        return False


def drop_pending(bot_id, chat_id, if_seq: Optional[int] = None) -> bool:
    """Remove a pendência do chat; com ``if_seq`` só remove se ainda for a mesma."""
    conn = _redis()
    if not conn:
        return False
    try:
        if if_seq is not None:
            current = load_pending(bot_id, chat_id)
            if not current or int(current.get('seq') or 0) != int(if_seq):
                return False
        conn.hdel(_pending_key(bot_id), str(chat_id))
        return True
    except Exception as exc:
        logger.warning(f'⚠️ [Atendimento IA] falha ao limpar fila de retry: {exc}')
        return False


def clear_pending(bot_id, chat_id) -> None:
    """Resposta entregue por outro caminho: a pendência antiga não deve voltar."""
    if not bot_id or not chat_id:
        return
    drop_pending(bot_id, chat_id)


def _schedule(bot_id, chat_id, record: Dict[str, Any]) -> bool:
    """Agenda a próxima tentativa via rq-scheduler (mesmo esquema dos timers)."""
    try:
        from tasks_async import marathon_queue
    except Exception as exc:
        logger.warning(f'⚠️ [Atendimento IA] fila RQ indisponível: {exc}')
        return False
    if not marathon_queue:
        logger.warning('⚠️ [Atendimento IA] marathon_queue nula — retry não agendado')
        return False

    attempt = int(record.get('attempt') or 0)
    delay = next_backoff(attempt)
    try:
        marathon_queue.enqueue_in(
            timedelta(seconds=delay),
            run_retry,
            int(bot_id),
            str(chat_id),
            int(record.get('seq') or 0),
            job_id=f'ai:retry:{bot_id}:{chat_id}:{record.get("seq")}:{attempt}',
        )
    except Exception as exc:
        logger.warning(f'⚠️ [Atendimento IA] falha ao agendar retry: {exc}')
        return False
    logger.info(
        f'🕒 [Atendimento IA] retry agendado em {delay}s '
        f'(bot={bot_id} chat={chat_id} seq={record.get("seq")} tentativa={attempt + 1})'
    )
    return True


def enqueue_pending(
    bot_id,
    chat_id,
    *,
    text: str,
    first_name: str = '',
    username: str = '',
    reset: bool = False,
    message: Optional[Dict[str, Any]] = None,
    button_info: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Substitui a pendência do chat pela mensagem atual e agenda a retentativa.

    Devolve o registro gravado, ou None quando não deu para enfileirar (nesse
    caso o chamador mantém o fallback antigo).
    """
    conn = _redis()
    if not conn:
        return None
    try:
        seq = int(conn.incr(SEQ_KEY))
    except Exception as exc:
        logger.warning(f'⚠️ [Atendimento IA] falha ao gerar seq do retry: {exc}')
        return None

    record = {
        'seq': seq,
        'chat_id': str(chat_id),
        'queued_at': time.time(),
        'attempt': 0,
        'text': str(text or ''),
        'first_name': str(first_name or ''),
        'username': str(username or ''),
        'reset': bool(reset),
        'message': _slim_message(message),
        'button_info': button_info or None,
    }
    if not save_pending(bot_id, chat_id, record):
        return None
    if not _schedule(bot_id, chat_id, record):
        drop_pending(bot_id, chat_id, if_seq=seq)
        return None
    logger.warning(
        f'📥 [Atendimento IA] resposta enfileirada para retry '
        f'(bot={bot_id} chat={chat_id} seq={seq})'
    )
    return record


def _keep_reset(bot_id, chat_id, record: Dict[str, Any]) -> None:
    """Pendência descartada sem resposta: o próximo texto precisa de reset."""
    if not record.get('reset'):
        return
    try:
        from internal_logic.services.atendimento_ia_flow import mark_reset
        mark_reset(bot_id, chat_id)
    except Exception:
        pass


def _reschedule(bot_id, chat_id, record: Dict[str, Any], reason: str) -> None:
    record = dict(record)
    record['attempt'] = int(record.get('attempt') or 0) + 1
    if not save_pending(bot_id, chat_id, record):
        return
    if not _schedule(bot_id, chat_id, record):
        logger.warning(
            f'⚠️ [Atendimento IA] retry perdido sem fila ({reason}) bot={bot_id} chat={chat_id}'
        )
        _keep_reset(bot_id, chat_id, record)


def _api_ok(config: AtendimentoIAConfig) -> bool:
    try:
        data = health(config)
    except Exception as exc:
        logger.info(
            f'🩺 [Atendimento IA] /health fora ({getattr(exc, "code", exc)}) — retry aguarda'
        )
        return False
    return data.get('status') == 'ok'


def _load_bot(bot_id):
    from internal_logic.core.models import Bot
    return Bot.query.get(int(bot_id))


def run_retry(bot_id, chat_id, seq) -> str:
    """Job RQ: tenta entregar a resposta pendente do chat.

    Devolve o desfecho ('sent', 'api_down', 'retry', 'superseded', 'expired',
    'dropped', 'gone', 'not_configured', 'bot_off') só para log/diagnóstico.
    """
    with _get_app().app_context():
        record = load_pending(bot_id, chat_id)
        if not record:
            return 'gone'
        if int(record.get('seq') or 0) != int(seq or 0):
            # Chegou mensagem mais nova: ela é a única que deve ser respondida.
            return 'superseded'
        if time.time() - float(record.get('queued_at') or 0) > QUEUE_TTL_SECONDS:
            logger.warning(
                f'⌛ [Atendimento IA] retry expirado (24h), descartando bot={bot_id} chat={chat_id}'
            )
            if drop_pending(bot_id, chat_id, if_seq=seq):
                _keep_reset(bot_id, chat_id, record)
            return 'expired'

        from internal_logic.services.atendimento_ia_flow import (
            deliver_reply,
            runtime_config,
        )

        config = runtime_config(bot_id)
        if not config:
            drop_pending(bot_id, chat_id, if_seq=seq)
            return 'not_configured'

        try:
            bot = _load_bot(bot_id)
        except Exception as exc:
            logger.warning(f'⚠️ [Atendimento IA] bot {bot_id} não carregou no retry: {exc}')
            drop_pending(bot_id, chat_id, if_seq=seq)
            return 'bot_off'
        if (not bot or not getattr(bot, 'token', None)
                or getattr(bot, 'manually_disabled', False)
                or getattr(bot, 'is_active', True) is False):
            # Bot pausado/desligado durante a queda não deve responder atrasado.
            drop_pending(bot_id, chat_id, if_seq=seq)
            return 'bot_off'

        if not _api_ok(config):
            _reschedule(bot_id, chat_id, record, 'api_down')
            return 'api_down'

        try:
            chat_value = int(record.get('chat_id'))
        except (TypeError, ValueError):
            chat_value = record.get('chat_id')

        try:
            payload = reply(
                config, chat_value, record.get('text') or '',
                record.get('first_name') or '', record.get('username') or '',
                bool(record.get('reset')),
            )
        except Exception as exc:
            if is_retryable_error(exc):
                _reschedule(bot_id, chat_id, record, 'reply_failed')
                return 'retry'
            logger.warning(
                f'⚠️ [Atendimento IA] retry descartado por erro não retentável '
                f'({getattr(exc, "code", type(exc).__name__)}): {exc}'
            )
            if drop_pending(bot_id, chat_id, if_seq=seq):
                _keep_reset(bot_id, chat_id, record)
            return 'dropped'

        try:
            from bot_manager import BotManager
            manager = BotManager(
                socketio=None, scheduler=None,
                user_id=getattr(bot, 'user_id', None) or 1,
            )
            deliver_reply(
                manager, bot_id, bot.token, chat_id,
                record.get('message') or {}, config, payload,
                record.get('button_info'),
            )
        except Exception as exc:
            logger.error(f'❌ [Atendimento IA] falha ao entregar retry: {exc}', exc_info=True)
            drop_pending(bot_id, chat_id, if_seq=seq)
            return 'render_failed'

        drop_pending(bot_id, chat_id, if_seq=seq)
        logger.info(
            f'✅ [Atendimento IA] retry entregue (bot={bot_id} chat={chat_id} seq={seq} '
            f'tentativa={int(record.get("attempt") or 0) + 1})'
        )
        return 'sent'
