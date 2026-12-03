"""Keep-alive e vigilância da conexão com o Atendimento IA.

O túnel até a API esfria quando fica sem tráfego, e a primeira mensagem depois
disso paga a reconexão (ou falha). Um GET /health por minuto mantém a conexão
quente e, de quebra, mostra se o gateway parou de escrever no LLM
(``llm_writes=false``) ou se a fila do LLM está crescendo.

Regras:
- 1 requisição por minuto por bot com IA ligada: carga desprezível dos dois lados;
- o estado fica em Redis (``ai:health:<bot>``) para painel e suporte;
- log só quando o estado muda, para não poluir.
"""
import json
import logging
import time
from datetime import timedelta

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 60
STATE_KEY = 'ai:health:{bot_id}'
NEXT_LOCK = 'gb:scheduler:ai:keepalive:cycle_lock'


def _redis():
    try:
        from internal_logic.core.redis_manager import get_redis_connection
        return get_redis_connection()
    except Exception:
        return None


def _load_state(conn, bot_id):
    try:
        raw = conn.get(STATE_KEY.format(bot_id=bot_id)) if conn else None
        if not raw:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode('utf-8', 'ignore')
        return json.loads(raw)
    except Exception:
        return None


def _save_state(conn, bot_id, state):
    if not conn:
        return
    try:
        conn.setex(STATE_KEY.format(bot_id=bot_id), 900, json.dumps(state))
    except Exception:
        pass


def _log_change(bot_id, previous, current):
    was_ok = bool((previous or {}).get('ok'))
    is_ok = bool(current.get('ok'))
    if is_ok and not was_ok:
        logger.info(
            '✅ [Atendimento IA] conexão OK (bot=%s, %sms)',
            bot_id, current.get('ms'),
        )
    elif not is_ok and (previous is None or was_ok):
        logger.warning(
            '🚨 [Atendimento IA] conexão fora (bot=%s, %sms): %s',
            bot_id, current.get('ms'), current.get('error') or current.get('status'),
        )
    if is_ok and current.get('llm_writes') is False:
        logger.warning(
            '🚨 [Atendimento IA] gateway sem escrever no LLM (bot=%s, fila_llm=%s)',
            bot_id, current.get('fila_llm'),
        )


def ping_bot(bot_id) -> dict:
    """Mede a saúde da API de IA para um bot (uma chamada curta ao /health)."""
    from internal_logic.services.atendimento_ia_flow import runtime_config
    from internal_logic.services.atendimento_ia_service import health

    started = time.monotonic()
    cfg = runtime_config(bot_id)
    if not cfg:
        return {'ok': False, 'ms': 0, 'status': 'disabled', 'ts': int(time.time())}

    try:
        data = health(cfg)
    except Exception as exc:
        return {
            'ok': False,
            'ms': int((time.monotonic() - started) * 1000),
            'error': str(exc)[:200],
            'ts': int(time.time()),
        }

    return {
        'ok': data.get('status') == 'ok',
        'ms': int((time.monotonic() - started) * 1000),
        'status': data.get('status'),
        'llm_writes': data.get('llm_writes'),
        'fila_llm': data.get('fila_llm'),
        'model': data.get('model'),
        'ts': int(time.time()),
    }


def run_ai_health_ping() -> str:
    """Job periódico (fila marathon): pinga o /health e se reagenda."""
    try:
        from tasks_async import _get_rq_app
        app = _get_rq_app()
        with app.app_context():
            from internal_logic.core.models import BotConfig
            conn = _redis()
            bot_ids = [
                int(row.bot_id)
                for row in BotConfig.query.filter_by(ai_enabled=True).all()
                if row.bot_id
            ]
            for bot_id in bot_ids:
                current = ping_bot(bot_id)
                previous = _load_state(conn, bot_id)
                _save_state(conn, bot_id, current)
                _log_change(bot_id, previous, current)
    except Exception as exc:
        logger.error('❌ [Atendimento IA] keep-alive falhou: %s', exc, exc_info=True)
    finally:
        schedule_next()
    return 'ok'


def schedule_next(interval_seconds: int = INTERVAL_SECONDS) -> bool:
    """Agenda a próxima rodada (locks curtos evitam duplicata entre workers)."""
    try:
        from tasks_async import marathon_queue
        conn = _redis()
        if not marathon_queue or not conn:
            return False
        # O lock precisa expirar ANTES da próxima rodada; com 2x o intervalo
        # ele bloqueava o próprio reagendamento e o ping caía para 120s.
        lock_ttl = max(10, interval_seconds - 10)
        if not conn.set(NEXT_LOCK, '1', nx=True, ex=lock_ttl):
            return False
        # job_id fixo fazia o RQ reutilizar o job já finalizado e a rodada
        # seguinte só rodava ~2 min depois. ID único + lock = 1x/minuto.
        marathon_queue.enqueue_in(
            timedelta(seconds=interval_seconds),
            run_ai_health_ping,
            job_id=f'gb:ai:keepalive:{int(time.time())}',
        )
        return True
    except Exception as exc:
        logger.warning('⚠️ [Atendimento IA] falha ao agendar keep-alive: %s', exc)
        return False
