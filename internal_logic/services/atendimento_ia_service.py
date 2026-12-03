"""Cliente HTTP do serviço externo "Atendimento IA" (contrato v1).

O Grimbots continua dono do token, do envio no Telegram e do Pix. Aqui só
decidimos o que responder, avisamos eventos e consultamos saúde do serviço.
Qualquer falha é propagada como AtendimentoIAError para o chamador decidir
pelo fallback (fluxo normal do bot), sem retry e sem travar outros leads.
"""
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional

import requests
from requests.adapters import HTTPAdapter

logger = logging.getLogger(__name__)

REPLY_TIMEOUT_SECONDS = 45

# Conexão reaproveitada: sem isso cada mensagem abre um TLS novo e o túnel
# esfria. A sessão é por thread (requests.Session não é thread-safe) e o pool
# é pequeno para não segurar conexão à toa de nenhum dos lados.
_HTTP = threading.local()


def _http() -> requests.Session:
    session = getattr(_HTTP, 'session', None)
    if session is None:
        session = requests.Session()
        adapter = HTTPAdapter(pool_connections=2, pool_maxsize=4, pool_block=False)
        session.mount('https://', adapter)
        session.mount('http://', adapter)
        session.headers.update({'Connection': 'keep-alive'})
        _HTTP.session = session
    return session
EVENT_TIMEOUT_SECONDS = 10
HEALTH_TIMEOUT_SECONDS = 5


class AtendimentoIAError(Exception):
    """Falha de contrato/rede na API externa de Atendimento IA."""

    def __init__(self, code: str, message: str = ''):
        self.code = code
        self.message = message or code
        super().__init__(self.message)


RETRYABLE_CODES = ('timeout', 'network_error')


def is_retryable_error(exc) -> bool:
    """Só falha de rede/timeout ou HTTP 5xx justifica nova tentativa."""
    code = str(getattr(exc, 'code', '') or '')
    if code in RETRYABLE_CODES:
        return True
    if code.startswith('http_'):
        try:
            status = int(code.split('_', 1)[1])
        except (IndexError, ValueError):
            return False
        return 500 <= status <= 599
    return False


@dataclass(frozen=True)
class AtendimentoIAConfig:
    base_url: str
    bot_id: str
    api_key: str
    enabled: bool = True


def build_config(raw: Optional[Dict[str, Any]]) -> Optional[AtendimentoIAConfig]:
    """Monta a config a partir do BotConfig.to_dict(); None = desligado."""
    if not raw or not raw.get('ai_enabled'):
        return None
    base_url = str(raw.get('ai_base_url') or '').strip().rstrip('/')
    bot_id = str(raw.get('ai_bot_id') or '').strip()
    api_key = str(raw.get('ai_api_key') or '').strip()
    if not base_url or not bot_id or not api_key:
        return None
    return AtendimentoIAConfig(base_url=base_url, bot_id=bot_id, api_key=api_key)


def _require_config(config: Optional[AtendimentoIAConfig]) -> AtendimentoIAConfig:
    if not config:
        raise AtendimentoIAError('not_configured', 'Atendimento IA não configurado')
    return config


def _headers(config: AtendimentoIAConfig) -> Dict[str, str]:
    return {
        'Authorization': f'Bearer {config.api_key}',
        'Content-Type': 'application/json',
    }


def _check_response(response, context: str) -> Dict[str, Any]:
    if not 200 <= response.status_code < 300:
        raise AtendimentoIAError(
            f'http_{response.status_code}',
            f'{context}: HTTP {response.status_code}',
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise AtendimentoIAError('invalid_json', f'{context}: JSON inválido') from exc
    if not isinstance(data, dict):
        raise AtendimentoIAError('invalid_response', f'{context}: resposta não é objeto')
    return data


def reply(
    config: Optional[AtendimentoIAConfig],
    chat_id: int,
    text: str,
    first_name: str = '',
    username: str = '',
    reset: bool = False,
) -> Dict[str, Any]:
    """POST /v1/reply — timeout 45 s, sem retry."""
    cfg = _require_config(config)
    payload = {
        'bot_id': cfg.bot_id,
        'chat_id': chat_id,
        'text': text,
        'first_name': first_name or '',
        'username': username or '',
        'reset': bool(reset),
    }
    started = time.monotonic()
    try:
        response = _http().post(
            f'{cfg.base_url}/v1/reply',
            json=payload,
            headers=_headers(cfg),
            timeout=REPLY_TIMEOUT_SECONDS,
        )
    except requests.exceptions.Timeout as exc:
        raise AtendimentoIAError('timeout', '/v1/reply: timeout') from exc
    except requests.exceptions.RequestException as exc:
        raise AtendimentoIAError('network_error', f'/v1/reply: {exc}') from exc

    data = _check_response(response, '/v1/reply')
    if not isinstance(data.get('bubbles'), list):
        raise AtendimentoIAError('invalid_response', '/v1/reply: faltou bubbles')
    logger.info(
        '🤖 [Atendimento IA] reply chat=%s %sms stage=%s reason=%s bubbles=%s buttons=%s',
        chat_id, int((time.monotonic() - started) * 1000),
        data.get('stage'), data.get('reason'),
        len(data.get('bubbles') or []), len(data.get('buttons') or []),
    )
    if data.get('fallback'):
        logger.info('🤖 [Atendimento IA] resposta em fallback de roteiro (fallback=true)')
    return data


def send_event(
    config: Optional[AtendimentoIAConfig],
    chat_id: int,
    event: str,
    offer_id: Optional[str] = None,
    amount_cents: Optional[int] = None,
) -> bool:
    """POST /v1/events — falhas são erros, o chamador decide se engole."""
    cfg = _require_config(config)
    payload: Dict[str, Any] = {
        'bot_id': cfg.bot_id,
        'chat_id': chat_id,
        'event': event,
    }
    if offer_id is not None:
        payload['offer_id'] = offer_id
    if amount_cents is not None:
        payload['amount'] = amount_cents
    try:
        response = _http().post(
            f'{cfg.base_url}/v1/events',
            json=payload,
            headers=_headers(cfg),
            timeout=EVENT_TIMEOUT_SECONDS,
        )
    except requests.exceptions.RequestException as exc:
        raise AtendimentoIAError('network_error', f'/v1/events: {exc}') from exc
    _check_response(response, '/v1/events')
    logger.info(
        '🤖 [Atendimento IA] evento enviado: event=%s bot=%s chat=%s offer=%s cents=%s',
        event, cfg.bot_id, chat_id, offer_id, amount_cents,
    )
    return True


def notify_event(
    config: Optional[AtendimentoIAConfig],
    chat_id: int,
    event: str,
    offer_id: Optional[str] = None,
    amount_cents: Optional[int] = None,
) -> bool:
    """Best-effort: evento nunca pode quebrar o fluxo do bot."""
    try:
        return send_event(config, chat_id, event, offer_id, amount_cents)
    except Exception as exc:
        logger.warning(f'⚠️ [Atendimento IA] falha ao enviar evento {event}: {exc}')
        return False


def health(config: Optional[AtendimentoIAConfig]) -> Dict[str, Any]:
    """GET /health — sem autenticação."""
    cfg = _require_config(config)
    try:
        response = _http().get(
            f'{cfg.base_url}/health',
            timeout=HEALTH_TIMEOUT_SECONDS,
            headers=None,
        )
    except requests.exceptions.RequestException as exc:
        raise AtendimentoIAError('network_error', f'/health: {exc}') from exc
    return _check_response(response, '/health')


def apply_config_fields(config, data: Dict[str, Any]) -> None:
    """Aplica campos do painel ao BotConfig, preservando chave mascarada/vazia."""
    if 'ai_enabled' in data:
        config.ai_enabled = bool(data['ai_enabled'])
    if 'ai_base_url' in data:
        config.ai_base_url = str(data['ai_base_url'] or '').strip() or None
    if 'ai_bot_id' in data:
        config.ai_bot_id = str(data['ai_bot_id'] or '').strip() or None
    if 'ai_api_key' in data:
        value = str(data['ai_api_key'] or '').strip()
        if value and value != '••••••••':
            config.ai_api_key = value


def ai_health_payload(config: Optional[AtendimentoIAConfig]) -> Dict[str, Any]:
    """Resposta leve para o badge do painel; nunca expõe segredos."""
    if not config:
        return {'online': False, 'status': 'disabled', 'detail': ''}
    try:
        data = health(config)
    except Exception as exc:
        return {'online': False, 'status': 'error', 'detail': str(exc)}
    return {
        'online': data.get('status') == 'ok',
        'status': data.get('status') or 'unknown',
        'detail': data.get('model') or '',
    }


def extract_checkout_action(payload: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Valida action.start_checkout; amount é centavos inteiros vindos da API."""
    action = (payload or {}).get('action')
    if not isinstance(action, dict) or action.get('type') != 'start_checkout':
        return None
    offer_id = str(action.get('offer_id') or '').strip()
    amount = action.get('amount')
    if (not offer_id or isinstance(amount, bool)
            or not isinstance(amount, int) or amount <= 0):
        return None
    return {
        'offer_id': offer_id,
        'title': str(action.get('title') or '').strip(),
        'amount_cents': amount,
    }


def find_button_for_offer(payload: Optional[Dict[str, Any]], offer_id: str) -> Optional[Dict[str, Any]]:
    """Recupera o botão da API que corresponde ao offer_id escolhido."""
    for button in (payload or {}).get('buttons') or []:
        if not isinstance(button, dict):
            continue
        if str(button.get('offer_id') or '') == offer_id or str(button.get('action') or '') == f'buy:{offer_id}':
            return {
                'text': str(button.get('text') or ''),
                'action': str(button.get('action') or ''),
                'offer_id': str(button.get('offer_id') or ''),
                'amount': button.get('amount'),
            }
    return None
