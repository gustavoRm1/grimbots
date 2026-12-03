"""Integração do Atendimento IA no ciclo de mensagens do Grimbots.

Texto livre e cliques nos botões da IA são interceptados aqui. Falha de
rede/5xx não descarta a resposta: a mensagem do chat entra na fila de retry
(`atendimento_ia_retry`) e é entregue quando a API volta. Falhas de contrato
(4xx, resposta inválida) continuam devolvendo o lead ao fluxo normal.
"""
import json
import logging
import os
import re
import tempfile
import time
from typing import Any, Callable, Dict, Optional

from internal_logic.services.atendimento_ia_render import render_reply
from internal_logic.services.atendimento_ia_retry import (
    clear_pending,
    enqueue_pending,
)
from internal_logic.services.atendimento_ia_service import (
    AtendimentoIAConfig,
    AtendimentoIAError,
    build_config,
    find_button_for_offer,
    is_retryable_error,
    notify_event,
    reply,
)

logger = logging.getLogger(__name__)

OPT_OUT_PHRASES = (
    'pare', 'parar', 'sair', 'cancelar', 'não quero mais', 'nao quero mais',
    'não quero receber', 'nao quero receber', 'me tire', 'remover',
    '/stop', '/cancel', '/unsubscribe',
)
RESET_TTL_SECONDS = 3600
BUTTONS_TTL_SECONDS = 3600


def _redis():
    try:
        from internal_logic.core.redis_manager import get_redis_connection
        return get_redis_connection()
    except Exception:
        return None


def _reset_key(bot_id, chat_id):
    return f'ai:reset:{bot_id}:{chat_id}'


def _buttons_key(bot_id, chat_id):
    return f'ai:buttons:{bot_id}:{chat_id}'


def mark_reset(bot_id, chat_id) -> None:
    """Chamado no /start: próximo texto viaja com reset=true."""
    try:
        conn = _redis()
        if conn:
            conn.setex(_reset_key(bot_id, chat_id), RESET_TTL_SECONDS, '1')
    except Exception as exc:
        logger.warning(f'⚠️ [Atendimento IA] falha ao marcar reset: {exc}')


def consume_reset(bot_id, chat_id) -> bool:
    try:
        conn = _redis()
        if not conn:
            return False
        marked = bool(conn.get(_reset_key(bot_id, chat_id)))
        if marked:
            conn.delete(_reset_key(bot_id, chat_id))
        return marked
    except Exception as exc:
        logger.warning(f'⚠️ [Atendimento IA] falha ao consumir reset: {exc}')
        return False


def remember_buttons(bot_id, chat_id, buttons) -> None:
    """Guarda callback_data -> texto/offers da API (para checkout sem action)."""
    try:
        conn = _redis()
        if not conn:
            return
        key = _buttons_key(bot_id, chat_id)
        mapping = {}
        for button in buttons or []:
            if not isinstance(button, dict):
                continue
            action = str(button.get('action') or '').strip()
            text = str(button.get('text') or '').strip()
            if not action or not text:
                continue
            amount = button.get('amount')
            if isinstance(amount, bool) or not isinstance(amount, int):
                amount = None
            mapping[action] = json.dumps({
                'text': text,
                'action': action,
                'offer_id': str(button.get('offer_id') or '').strip(),
                'amount': amount,
            }, ensure_ascii=False)
        if mapping:
            conn.hset(key, mapping=mapping)
            conn.expire(key, BUTTONS_TTL_SECONDS)
    except Exception as exc:
        logger.warning(f'⚠️ [Atendimento IA] falha ao guardar botões: {exc}')


def _decode_button(value) -> Dict[str, Any]:
    """Aceita JSON novo e o texto puro gravado pela versão anterior."""
    raw = value.decode('utf-8') if isinstance(value, bytes) else str(value or '')
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            amount = data.get('amount')
            if isinstance(amount, bool) or not isinstance(amount, int):
                amount = None
            return {
                'text': str(data.get('text') or '').strip(),
                'action': str(data.get('action') or '').strip(),
                'offer_id': str(data.get('offer_id') or '').strip(),
                'amount': amount,
            }
    except (ValueError, TypeError):
        pass
    return {'text': raw, 'action': '', 'offer_id': '', 'amount': None}


def pop_button_data(bot_id, chat_id, callback_data) -> Optional[Dict[str, Any]]:
    try:
        conn = _redis()
        if not conn or not callback_data:
            return None
        key = _buttons_key(bot_id, chat_id)
        raw = conn.hget(key, str(callback_data))
        if not raw:
            return None
        conn.hdel(key, str(callback_data))
        return _decode_button(raw)
    except Exception as exc:
        logger.warning(f'⚠️ [Atendimento IA] falha ao ler botão: {exc}')
        return None


def pop_button_text(bot_id, chat_id, callback_data) -> Optional[str]:
    data = pop_button_data(bot_id, chat_id, callback_data)
    return data['text'] if data else None


def runtime_config(bot_id) -> Optional[AtendimentoIAConfig]:
    """Lê a config do banco (não do cache, que devolve a chave mascarada)."""
    try:
        from internal_logic.core.models import BotConfig
        cfg = BotConfig.query.filter_by(bot_id=int(bot_id)).first()
        if not cfg:
            return None
        return build_config({
            'ai_enabled': cfg.ai_enabled,
            'ai_base_url': cfg.ai_base_url,
            'ai_bot_id': cfg.ai_bot_id,
            'ai_api_key': cfg.ai_api_key,
        })
    except Exception as exc:
        logger.warning(f'⚠️ [Atendimento IA] falha ao carregar config do bot {bot_id}: {exc}')
        return None


def should_skip_ai_step(bot_id, step: Dict[str, Any]) -> bool:
    """Com o novo toggle ligado, o nó 'ai' antigo não pode responder."""
    if str((step or {}).get('type') or '').strip().lower() != 'ai':
        return False
    return runtime_config(bot_id) is not None


def is_opt_out(text: str) -> bool:
    normalized = ' '.join(str(text or '').strip().lower().split())
    words = set(re.findall(r'\w+', normalized))
    for phrase in OPT_OUT_PHRASES:
        if ' ' in phrase:
            if phrase in normalized:
                return True
        elif phrase.lstrip('/') in words:
            return True
    return False


def _send_text(manager, token, chat_id, bot_id, text):
    manager.send_telegram_message(
        token=token, chat_id=str(chat_id), message=text,
        bot_id=bot_id, save_message=True,
    )


def _send_media(manager, token, chat_id, kind, content, name):
    suffix = os.path.splitext(name)[1] or ('.jpg' if kind == 'photo' else '.mp4')
    path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp.write(content)
            path = tmp.name
        manager.send_telegram_file(
            token=token, chat_id=str(chat_id), file_path=path,
            message='', media_type=kind,
        )
    finally:
        if path and os.path.exists(path):
            try:
                os.unlink(path)
            except OSError:
                pass


def _send_buttons(manager, token, chat_id, bot_id, buttons, message=None):
    """Um botão por linha: rótulos longos da API não são cortados pelo Telegram."""
    keyboard = []
    for button in buttons or []:
        if not isinstance(button, dict):
            continue
        text = str(button.get('text') or '').strip()
        action = str(button.get('action') or '').strip()
        if text and action:
            keyboard.append([{'text': text, 'callback_data': action}])
    if not keyboard:
        return
    remember_buttons(bot_id, chat_id, buttons)
    manager.send_telegram_message(
        token=token, chat_id=str(chat_id),
        message=(str(message).strip() if message else 'Escolha uma opção:'),
        buttons=keyboard, bot_id=bot_id, save_message=True,
    )


def _typing(manager, token, chat_id):
    try:
        manager.messenger.send_chat_action(token, str(chat_id), 'typing')
    except Exception:
        pass


def _react(manager, token, chat_id, message_id, emoji):
    if not message_id:
        return
    try:
        manager.messenger.send_reaction(token, str(chat_id), message_id, emoji)
    except Exception as exc:
        logger.warning(f'⚠️ [Atendimento IA] reação ignorada: {exc}')


def _mark_purchase_reported(payment) -> None:
    try:
        from internal_logic.core.extensions import db
        payment.ai_purchase_reported = True
        db.session.commit()
    except Exception as exc:
        logger.warning(f'⚠️ [Atendimento IA] falha ao markar purchase reportado: {exc}')
        try:
            db.session.rollback()
        except Exception:
            pass


def notify_blocked(bot_id, chat_id) -> bool:
    """Avisa `blocked` uma vez por chat (dedupe curto em Redis)."""
    if not bot_id or not chat_id:
        return False
    key = f'ai:blocked:{bot_id}:{chat_id}'
    try:
        conn = _redis()
        if not conn:
            return False
        if conn.get(key):
            return False
        conn.setex(key, 86400, '1')
    except Exception as exc:
        logger.warning(f'⚠️ [Atendimento IA] falha no dedupe de blocked: {exc}')
        return False

    config = runtime_config(bot_id)
    if not config:
        return False
    return notify_event(config, chat_id, 'blocked')


def notify_purchase_from_payment(payment) -> bool:
    """Avisa /v1/events depois que o Pix foi confirmado (no máximo uma vez)."""
    if not payment or not getattr(payment, 'ai_offer_id', None):
        return False
    if getattr(payment, 'ai_purchase_reported', False):
        return False

    config = runtime_config(payment.bot_id)
    if not config:
        return False

    try:
        chat_id = int(payment.customer_user_id)
    except (TypeError, ValueError):
        chat_id = payment.customer_user_id

    amount_cents = getattr(payment, 'ai_amount_cents', None)
    if amount_cents is None:
        try:
            amount_cents = int(round(float(payment.amount) * 100))
        except (TypeError, ValueError):
            amount_cents = 0

    if notify_event(config, chat_id, 'purchase', payment.ai_offer_id, amount_cents):
        _mark_purchase_reported(payment)
        return True
    return False


def _attach_ai_to_payment(payment_id, offer_id, amount_cents):
    if not payment_id:
        return
    try:
        from internal_logic.core.extensions import db
        from internal_logic.core.models import Payment
        payment = Payment.query.filter_by(payment_id=str(payment_id)).first()
        if payment:
            payment.ai_offer_id = offer_id
            payment.ai_amount_cents = amount_cents
            db.session.commit()
    except Exception as exc:
        logger.warning(f'⚠️ [Atendimento IA] falha ao marcar payment {payment_id}: {exc}')
        try:
            db.session.rollback()
        except Exception:
            pass


def _checkout_from_button(button_info) -> Optional[Dict[str, Any]]:
    """Fallback: a API nem sempre manda action.start_checkout no clique."""
    info = button_info or {}
    offer_id = str(info.get('offer_id') or '').strip()
    amount = info.get('amount')
    if (not offer_id or isinstance(amount, bool)
            or not isinstance(amount, int) or amount <= 0):
        return None
    return {
        'offer_id': offer_id,
        'title': str(info.get('text') or '').strip(),
        'amount_cents': amount,
    }


def _start_checkout(manager, token, chat_id, message, bot_id, action, payload):
    offer_id = action['offer_id']
    amount_cents = action['amount_cents']
    button = find_button_for_offer(payload, offer_id) or {}
    description = action.get('title') or button.get('text') or 'Plano'
    user = message.get('from') or {}

    pix = manager._generate_pix_payment(
        bot_id=bot_id,
        amount=amount_cents / 100.0,
        description=description,
        customer_name=str(user.get('first_name') or ''),
        customer_username=str(user.get('username') or ''),
        customer_user_id=str(user.get('id') or ''),
        button_config=button or None,
    )
    if not pix or not pix.get('pix_code'):
        logger.warning('⚠️ [Atendimento IA] não foi possível gerar o Pix do checkout')
        return None

    payment_message = f"""🎯 <b>Produto:</b> {description}
💰 <b>Valor:</b> R$ {amount_cents / 100.0:.2f}

📱 <b>PIX Copia e Cola:</b>
<code>{pix['pix_code']}</code>

<i>👆 Toque no código acima para copiar</i>

⏰ <b>Válido por:</b> 30 minutos

💡 <b>Após pagar, clique no botão abaixo para verificar e receber seu acesso!</b>"""
    manager.send_telegram_message(
        token=token,
        chat_id=str(chat_id),
        message=payment_message.strip(),
        buttons=[{
            'text': '✅ Verificar Pagamento',
            'callback_data': f'verify_{pix.get("payment_id")}',
        }],
        bot_id=bot_id,
        save_message=True,
    )
    _attach_ai_to_payment(pix.get('payment_id'), offer_id, amount_cents)
    logger.info(
        '🤖 [Atendimento IA] Pix gerado: offer=%s cents=%s payment=%s',
        offer_id, amount_cents, pix.get('payment_id'),
    )
    return {'offer_id': offer_id, 'amount_cents': amount_cents}


def deliver_reply(manager, bot_id, token, chat_id, message, config, payload, button_info=None):
    """Renderiza a resposta da IA e dispara o checkout quando houver action.

    Mesma entrega para o caminho normal e para o retry: muda só quem chamou.
    """
    message = message or {}
    action = render_reply(
        payload, config,
        send_text=lambda value: _send_text(manager, token, chat_id, bot_id, value),
        send_media=lambda kind, content, name: _send_media(manager, token, chat_id, kind, content, name),
        send_buttons=lambda buttons, bubble=None: _send_buttons(
            manager, token, chat_id, bot_id, buttons, bubble,
        ),
        react=lambda emoji: _react(
            manager, token, chat_id,
            message.get('message_id') or (message.get('message') or {}).get('message_id'),
            emoji,
        ),
        typing=lambda: _typing(manager, token, chat_id),
        wait=time.sleep,
    )
    if not action and button_info:
        button_action = _checkout_from_button(button_info)
        if button_action:
            logger.info(
                '🤖 [Atendimento IA] checkout via botão sem action da API: offer=%s cents=%s',
                button_action['offer_id'], button_action['amount_cents'],
            )
            action = button_action
    checkout = _start_checkout(manager, token, chat_id, message, bot_id, action, payload) if action else None

    if not (
        payload.get('bubbles') or payload.get('media')
        or payload.get('buttons') or action
    ):
        # Sem isso, "200 com zero bubbles" (ex.: lead_bloqueado) passa batido.
        logger.warning(
            '⚠️ [Atendimento IA] resposta sem conteúdo (chat=%s stage=%s reason=%s) — nada enviado',
            chat_id, payload.get('stage'), payload.get('reason'),
        )

    result = {'processed': True, 'engine': 'atendimento_ia', 'checkout': checkout}
    if payload.get('fallback'):
        result['fallback'] = True
    return result


def handle_text(
    manager,
    bot_id,
    token,
    config,
    chat_id,
    message,
    fallback: Callable[[], Dict[str, Any]],
    text_override: Optional[str] = None,
    button_info: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Intercepta texto livre; em qualquer falha chama fallback uma única vez."""
    def _fallback():
        # Normaliza o retorno para o caller não reprocessar a mesma mensagem.
        result = fallback()
        if isinstance(result, dict) and result.get('processed'):
            return result
        return {'processed': True, 'engine': 'flow'}

    cfg = runtime_config(bot_id)
    if not cfg:
        return _fallback()

    text = text_override if text_override is not None else str(message.get('text') or '').strip()
    if not text:
        return _fallback()

    if text_override is None and is_opt_out(text):
        notify_event(cfg, chat_id, 'opted_out')
        return {'processed': True, 'engine': 'atendimento_ia', 'event': 'opted_out'}

    user = message.get('from') or {}
    reset = consume_reset(bot_id, chat_id) if text_override is None else False
    try:
        payload = reply(
            cfg, chat_id, text,
            str(user.get('first_name') or ''),
            str(user.get('username') or ''),
            reset,
        )
    except Exception as exc:
        code = getattr(exc, 'code', type(exc).__name__)
        if is_retryable_error(exc):
            queued = enqueue_pending(
                bot_id, chat_id,
                text=text,
                first_name=str(user.get('first_name') or ''),
                username=str(user.get('username') or ''),
                reset=reset,
                message=message,
                button_info=button_info,
            )
            if queued:
                # Sem fallback: a resposta pendente chega quando a API voltar.
                logger.warning(
                    f'⏳ [Atendimento IA] {code} — mensagem do chat {chat_id} na fila de retry'
                )
                return {'processed': True, 'engine': 'atendimento_ia', 'queued': True}
        logger.warning(f'⚠️ [Atendimento IA] chamada falhou ({code}): {exc} — usando fluxo normal')
        if reset and text_override is None:
            mark_reset(bot_id, chat_id)
        return _fallback()

    clear_pending(bot_id, chat_id)
    try:
        return deliver_reply(
            manager, bot_id, token, chat_id, message, cfg, payload, button_info,
        )
    except Exception as exc:
        # A resposta da IA já chegou: NÃO cai no fallback (evita duas respostas).
        logger.error(f'❌ [Atendimento IA] falha ao renderizar resposta: {exc}', exc_info=True)
        return {'processed': True, 'engine': 'atendimento_ia', 'error': 'render_failed'}


def handle_start(manager, bot_id, token, config, chat_id, message):
    """Abertura do Atendimento IA no evento /start (lead novo ou reengajamento).

    O contrato trata text='/start' como caso especial e devolve a abertura fixa
    da persona. Reaproveita o caminho do texto livre — timeout, fila de retry e
    entrega — sem consumir reset e sem tratar opt-out: o lead pediu para
    começar de novo, então a abertura sempre sai.
    """
    return handle_text(
        manager, bot_id, token, config, chat_id, message,
        fallback=lambda: {'processed': True, 'engine': 'flow'},
        text_override='/start',
    )


def handle_callback(
    manager,
    bot_id,
    token,
    config,
    chat_id,
    callback,
    fallback: Callable[[], Dict[str, Any]],
) -> bool:
    """Intercepta somente botões que a IA enviou; demais callbacks seguem normais."""
    cfg = runtime_config(bot_id)
    if not cfg:
        return False
    data = str(callback.get('data') or '')
    button_info = pop_button_data(bot_id, chat_id, data)
    text = (button_info or {}).get('text') or ''
    if not text:
        return False

    try:
        manager.messenger.answer_callback_query(token, str(callback.get('id') or ''))
    except Exception:
        pass

    message = dict(callback.get('message') or {})
    message['from'] = callback.get('from') or message.get('from') or {}
    message['text'] = text
    handle_text(
        manager, bot_id, token, config, chat_id, message, fallback,
        text_override=text, button_info=button_info,
    )
    return True
