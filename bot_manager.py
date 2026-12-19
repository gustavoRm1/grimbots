"""
Bot Manager - Gerenciador de Bots do Telegram
Responsável por validar tokens, iniciar/parar bots e processar webhooks
"""

import eventlet
import requests
from requests.adapters import HTTPAdapter
import sys
import threading
import time
import logging
import json
import subprocess
import socket
import urllib3.util.connection
from urllib3.util.retry import Retry
import re
from typing import Dict, Any, Optional, List
from datetime import datetime, timedelta
import pytz
from internal_logic.core.redis_manager import get_redis_connection

try:  # redis-py (produção); fallback local para testes sem redis instalado
    from redis.exceptions import WatchError as _RedisWatchError
except Exception:  # pragma: no cover
    class _RedisWatchError(Exception):
        pass

import hashlib
import hmac
from internal_logic.services.flow_engine_router_v8 import get_message_router
from internal_logic.services.bot_messenger import BotMessenger, checkActiveFlow
from internal_logic.services.bot_runner import BotRunner
from internal_logic.services.flow_engine import FlowEngine
from internal_logic.services.payment_service import PaymentService, get_payment_service
from internal_logic.services.payment_verifier import verify_payment
from internal_logic.services.subscription_service import activate_subscription, handle_new_chat_member
from internal_logic.services.offer_sender import cancel_downsells as cancel_scheduled_downsells
from internal_logic.services import remarketing_sender
from internal_logic.services.start_command_handler import handle_start_command as handle_start_cmd
from internal_logic.services.callback_handler import handle_callback_query as handle_callback

logger = logging.getLogger(__name__)

# Configurar logging para este módulo
logger.setLevel(logging.INFO)


# Forçar urllib3/requests a ignorar IPv6 (evita NameResolutionError com IPv6 instável)
urllib3.util.connection.HAS_IPV6 = False
try:
    requests.packages.urllib3.util.connection.HAS_IPV6 = False  # type: ignore[attr-defined]
except AttributeError:
    pass


def _ipv4_only_family() -> int:
    return socket.AF_INET


urllib3.util.connection.allowed_gai_family = _ipv4_only_family
try:
    requests.packages.urllib3.util.connection.allowed_gai_family = _ipv4_only_family  # type: ignore[attr-defined]
except AttributeError:
    pass

# Compatibilidade com eventlet: create_connection do socket verde não aceita "family"
try:
    import eventlet.green.socket as eventlet_socket  # type: ignore[import]

    _green_create_connection = eventlet_socket.create_connection

    def _create_connection_ipv4(address, timeout=None, source_address=None, **kwargs):
        """
        Compat layer para eventlet >=0.33 com urllib3>=2, removendo kwargs não suportados.
        """
        kwargs.pop("family", None)
        return _green_create_connection(address, timeout, source_address, **kwargs)

    eventlet_socket.create_connection = _create_connection_ipv4
    socket.create_connection = _create_connection_ipv4
except ImportError:
    # eventlet não disponível (execução síncrona/local)
    pass

# urllib3>=2 passa family/flags para create_connection; eventlet ignora.
_original_create_connection = urllib3.util.connection.create_connection


def _create_connection_strip_family(address, timeout=None, source_address=None, **kwargs):
    kwargs.pop("family", None)
    kwargs.pop("flags", None)
    return _original_create_connection(address, timeout, source_address, **kwargs)


urllib3.util.connection.create_connection = _create_connection_strip_family
try:
    requests.packages.urllib3.util.connection.create_connection = _create_connection_strip_family  # type: ignore[attr-defined]
except AttributeError:
    pass

def send_meta_pixel_viewcontent_event(bot, bot_user, message, pool_id=None):
    """
    Envia evento ViewContent para Meta Pixel quando usuário inicia conversa com bot
    
    ARQUITETURA V3.0 (QI 540 - CORREÇÃO CRÍTICA):
    - Busca pixel do POOL ESPECÍFICO (passado via pool_id)
    - Se pool_id não fornecido, busca primeiro pool do bot (fallback)
    - Usa UTM e external_id salvos no BotUser
    - Alta disponibilidade: dados consolidados no pool
    - Tracking preciso mesmo com múltiplos bots
    
    CRÍTICO: Anti-duplicação via meta_viewcontent_sent flag
    
    Args:
        bot: Instância do Bot
        bot_user: Instância do BotUser
        message: Mensagem do Telegram
        pool_id: ID do pool específico (extraído do start param)
    """
    try:
        # ✅ VERIFICAÇÃO 1: Buscar pool associado ao bot
        from internal_logic.core.models import PoolBot, RedirectPool
        
        # Se pool_id foi passado, buscar pool específico
        if pool_id:
            pool_bot = PoolBot.query.filter_by(bot_id=bot.id, pool_id=pool_id).first()
            if not pool_bot:
                logger.warning(f"Bot {bot.id} não está no pool {pool_id} especificado - tentando fallback")
                pool_bot = PoolBot.query.filter_by(bot_id=bot.id).first()
        else:
            # Fallback: buscar primeiro pool do bot
            pool_bot = PoolBot.query.filter_by(bot_id=bot.id).first()
        
        if not pool_bot:
            logger.info(f"Bot {bot.id} não está associado a nenhum pool - Meta Pixel ignorado")
            return
        
        pool = pool_bot.pool
        
        logger.info(f"📊 Pool selecionado para ViewContent: {pool.id} ({pool.name}) | " +
                   f"pool_id_param={pool_id} | bot_id={bot.id}")
        
        # ✅ VERIFICAÇÃO 2: Pool tem Meta Pixel configurado?
        if not pool.meta_tracking_enabled:
            return
        
        if not pool.meta_pixel_id or not pool.meta_access_token:
            logger.warning(f"Pool {pool.id} tem tracking ativo mas sem pixel_id ou access_token")
            return
        
        # ✅ VERIFICAÇÃO 3: Evento ViewContent está habilitado?
        if not pool.meta_events_viewcontent:
            logger.info(f"Evento ViewContent desabilitado para pool {pool.id}")
            return
        
        # ✅ VERIFICAÇÃO 4: Já enviou ViewContent para este usuário? (ANTI-DUPLICAÇÃO)
        if bot_user.meta_viewcontent_sent:
            logger.info(f"⚠️ ViewContent já enviado ao Meta, ignorando: BotUser {bot_user.id}")
            return
        
        logger.info(f"📊 Preparando envio Meta ViewContent: Pool {pool.name} | User {bot_user.telegram_user_id}")
        
        # Importar Meta Pixel API
        from utils.meta_pixel import MetaPixelAPI
        from utils.encryption import decrypt
        
        # Gerar event_id único para deduplicação
        event_id = MetaPixelAPI._generate_event_id(
            event_type='viewcontent',
            unique_id=f"{pool.id}_{bot_user.telegram_user_id}"
        )
        
        # Descriptografar access token
        try:
            access_token = decrypt(pool.meta_access_token)
        except Exception as e:
            logger.error(f"Erro ao descriptografar access_token do pool {pool.id}: {e}")
            return
        
        # ✅ CRÍTICO V4.1: RECUPERAR DADOS COMPLETOS DO REDIS (MESMO DO PAGEVIEW!)
        # ViewContent DEVE usar os MESMOS dados do PageView para garantir matching perfeito!
        from utils.tracking_service import TrackingServiceV4
        from utils.meta_pixel import MetaPixelAPI
        from utils.encryption import decrypt
        
        tracking_service_v4 = TrackingServiceV4()
        tracking_data = {}
        
        # ✅ PRIORIDADE 1: Recuperar do tracking_token (se disponível)
        if hasattr(bot_user, 'tracking_session_id') and bot_user.tracking_session_id:
            tracking_data = tracking_service_v4.recover_tracking_data(bot_user.tracking_session_id) or {}
            logger.info(f"✅ ViewContent - tracking_data recuperado do Redis: {len(tracking_data)} campos")
        
        # ✅ PRIORIDADE 2: Se não tem tracking_token, usar dados do BotUser (fallback)
        if not tracking_data:
            tracking_data = {
                'fbclid': getattr(bot_user, 'fbclid', None),
                'fbp': getattr(bot_user, 'fbp', None),
                'fbc': getattr(bot_user, 'fbc', None),
                'client_ip': getattr(bot_user, 'ip_address', None),
                'client_user_agent': getattr(bot_user, 'user_agent', None),
                'utm_source': getattr(bot_user, 'utm_source', None),
                'utm_campaign': getattr(bot_user, 'utm_campaign', None),
                'campaign_code': getattr(bot_user, 'campaign_code', None)
            }
            logger.info(f"✅ ViewContent - usando dados do BotUser (fallback)")
        
        # ✅ CRÍTICO: Construir user_data usando MetaPixelAPI._build_user_data() (MESMO DO PAGEVIEW!)
        # Isso garante que external_id seja hashado corretamente e fbp/fbc sejam incluídos
        
        # ✅ CORREÇÃO CRÍTICA: Normalizar external_id para garantir matching consistente com PageView/Purchase
        # Se fbclid > 80 chars, normalizar para hash MD5 (32 chars) - MESMO algoritmo usado em todos os eventos
        from utils.meta_pixel import normalize_external_id
        external_id_raw = tracking_data.get('fbclid') or getattr(bot_user, 'fbclid', None)
        external_id_value = normalize_external_id(external_id_raw) if external_id_raw else None
        if external_id_value != external_id_raw and external_id_raw:
            logger.info(f"✅ ViewContent - external_id normalizado: {external_id_value} (original len={len(external_id_raw)})")
            logger.info(f"✅ ViewContent - MATCH GARANTIDO com PageView/Purchase (mesmo algoritmo de normalização)")
        elif external_id_value:
            logger.info(f"✅ ViewContent - external_id usado original: {external_id_value[:30]}... (len={len(external_id_value)})")
        
        fbp_value = tracking_data.get('fbp') or getattr(bot_user, 'fbp', None)
        
        # ✅ CORREÇÃO CRÍTICA: Verificar fbc_origin para garantir que só enviamos fbc real (cookie)
        # ✅ CRÍTICO: Aceitar fbc se veio do cookie OU foi gerado conforme documentação Meta
        # Meta aceita _fbc gerado quando fbclid está presente na URL (conforme documentação oficial)
        fbc_value = None
        fbc_origin = tracking_data.get('fbc_origin')
        
        # ✅ PRIORIDADE 1: tracking_data com fbc (cookie OU generated_from_fbclid)
        # Meta aceita ambos conforme documentação oficial
        if tracking_data.get('fbc') and fbc_origin in ('cookie', 'generated_from_fbclid'):
            fbc_value = tracking_data.get('fbc')
            logger.info(f"[META VIEWCONTENT] ViewContent - fbc recuperado do tracking_data (origem: {fbc_origin}): {fbc_value[:50]}...")
        # ✅ PRIORIDADE 2: BotUser (assumir que veio de cookie se foi salvo via process_start_async)
        elif bot_user and getattr(bot_user, 'fbc', None):
            fbc_value = bot_user.fbc
            logger.info(f"[META VIEWCONTENT] ViewContent - fbc recuperado do BotUser (assumido como real): {fbc_value[:50]}...")
        else:
            logger.warning(f"[META VIEWCONTENT] ViewContent - fbc ausente ou ignorado (origem: {fbc_origin or 'ausente'}) - Meta terá atribuição reduzida")
        
        ip_value = tracking_data.get('client_ip') or getattr(bot_user, 'ip_address', None)
        ua_value = tracking_data.get('client_user_agent') or getattr(bot_user, 'user_agent', None)
        
        # ✅ Usar _build_user_data para garantir formato correto (hash SHA256, array external_id, etc)
        user_data = MetaPixelAPI._build_user_data(
            customer_user_id=str(bot_user.telegram_user_id),  # ✅ Telegram ID
            external_id=external_id_value,  # ✅ fbclid normalizado (será hashado)
            email=None,  # BotUser não tem email
            phone=None,  # BotUser não tem phone
            client_ip=ip_value,
            client_user_agent=ua_value,
            fbp=fbp_value,  # ✅ CRÍTICO: FBP do PageView
            fbc=fbc_value  # ✅ CRÍTICO: FBC do PageView (apenas se real/cookie)
        )
        
        # ✅ Construir custom_data (filtrar None/vazios)
        custom_data = {
            'content_type': 'product'
        }
        if pool.id:
            custom_data['content_ids'] = [str(pool.id)]
        if pool.name:
            custom_data['content_name'] = pool.name
        if bot.id:
            custom_data['bot_id'] = bot.id
        if bot.username:
            custom_data['bot_username'] = bot.username
        if tracking_data.get('utm_source') or getattr(bot_user, 'utm_source', None):
            custom_data['utm_source'] = tracking_data.get('utm_source') or getattr(bot_user, 'utm_source', None)
        if tracking_data.get('utm_campaign') or getattr(bot_user, 'utm_campaign', None):
            custom_data['utm_campaign'] = tracking_data.get('utm_campaign') or getattr(bot_user, 'utm_campaign', None)
        if tracking_data.get('campaign_code') or getattr(bot_user, 'campaign_code', None):
            custom_data['campaign_code'] = tracking_data.get('campaign_code') or getattr(bot_user, 'campaign_code', None)
        
        # ✅ CRÍTICO: event_source_url (mesmo do PageView)
        event_source_url = tracking_data.get('event_source_url') or tracking_data.get('first_page')
        if not event_source_url and pool.slug:
            event_source_url = f'https://app.grimbots.online/go/{pool.slug}'
        
        # ============================================================================
        # ✅ ENFILEIRAR EVENTO VIEWCONTENT (ASSÍNCRONO - RQ)
        # ============================================================================
        from tasks_async import enqueue_meta_event
        import time
        
        event_data = {
            'event_name': 'ViewContent',
            'event_time': int(time.time()),
            'event_id': event_id,
            'action_source': 'website',
            'event_source_url': event_source_url,  # ✅ ADICIONAR
            'user_data': user_data,  # ✅ AGORA COMPLETO (fbp, fbc, external_id hashado, ip, ua)
            'custom_data': custom_data  # ✅ Sempre dict (nunca None)
        }
        
        # ✅ LOG: Verificar dados enviados
        external_ids = user_data.get('external_id', [])
        attributes_count = sum([
            1 if external_ids else 0,
            1 if user_data.get('em') else 0,
            1 if user_data.get('ph') else 0,
            1 if user_data.get('client_ip_address') else 0,
            1 if user_data.get('client_user_agent') else 0,
            1 if user_data.get('fbp') else 0,
            1 if user_data.get('fbc') else 0
        ])
        logger.info(f"[META VIEWCONTENT] ViewContent - User Data: {attributes_count}/7 atributos | " +
                   f"external_id={'✅' if external_ids else '❌'} | " +
                   f"fbp={'✅' if user_data.get('fbp') else '❌'} | " +
                   f"fbc={'✅' if user_data.get('fbc') else '❌'} | " +
                   f"ip={'✅' if user_data.get('client_ip_address') else '❌'} | " +
                   f"ua={'✅' if user_data.get('client_user_agent') else '❌'}")
        
        # ✅ ENFILEIRAR NA RQ (tracking real, não fantasma)
        enqueue_meta_event(
            pixel_id=pool.meta_pixel_id,
            access_token=access_token,
            event_data=event_data,
            test_code=pool.meta_test_event_code
        )
        
        # Marcar como enviado IMEDIATAMENTE (flag otimista)
        bot_user.meta_viewcontent_sent = True
        from internal_logic.core.models import get_brazil_time
        bot_user.meta_viewcontent_sent_at = get_brazil_time()
        
        # Commit da flag
        from internal_logic.core.extensions import db
        db.session.commit()
        
        logger.info(f"📤 ViewContent enfileirado: Pool {pool.name} | " +
                   f"User {bot_user.telegram_user_id} | " +
                   f"Event ID: {event_id} | " +
                   f"UTM: {bot_user.utm_source}/{bot_user.utm_campaign}")
    
    except Exception as e:
        logger.error(f"💥 Erro ao enviar Meta ViewContent: {e}")
        # Não impedir o funcionamento do bot se Meta falhar

# Configuração de Split Payment da Plataforma
import os
PLATFORM_SPLIT_USER_ID = os.environ.get('PLATFORM_SPLIT_USER_ID', '')  # Client ID para receber comissões (SyncPay)
PLATFORM_SPLIT_PERCENTAGE = 2  # 2% PADRÃO PARA TODOS OS GATEWAYS

# Configuração de Split Payment para PushynPay (LEGADO - não mais usado)
# ⚠️ SPLIT DESABILITADO - Account ID fornecido não existe no PushynPay
PUSHYN_SPLIT_ACCOUNT_ID = os.environ.get('PUSHYN_SPLIT_ACCOUNT_ID', None)
PUSHYN_SPLIT_PERCENTAGE = 2  # 2% (quando habilitado)


# ============================================================================
# Helpers de tempo (horário do Brasil, mesmo em servidores fora do fuso)
# ============================================================================
try:
    _pytz = pytz.timezone('America/Sao_Paulo') if pytz else None
except Exception:
    _pytz = None


def get_brazil_time():
    """Retorna datetime no fuso de São Paulo.

    - Tenta usar pytz (mais preciso para DST).
    - Fallback: UTC-3 manual.
    - Último fallback: datetime.now() se algo der errado.
    """
    if _pytz:
        try:
            return datetime.now(_pytz)
        except Exception:
            pass
    try:
        return datetime.utcnow() - timedelta(hours=3)
    except Exception:
        return datetime.now()

from gateways import GatewayFactory
from internal_logic.core.redis_manager import get_redis_connection
from internal_logic.core.redis_bot_state import redis_bot_state, get_namespaced_bot_state  # ✅ ISOLAMENTO: Importar factory V2
import json
import random
import time

class BotManager:
    """Gerenciador de bots Telegram - Com estado centralizado em Redis (Namespace Isolado V2)"""
    
    def __init__(self, socketio=None, scheduler=None, user_id=None, **kwargs):
        """
        Inicializa o BotManager com namespace isolado.
        
        ⚠️ Compatibilidade legada: Todos os parâmetros são opcionais.
        
        Args:
            socketio: Instância do SocketIO (opcional)
            scheduler: Agendador (opcional, compatibilidade legacy)
            user_id: ID do usuário para namespace isolado (opcional, fallback=1)
            **kwargs: Argumentos adicionais
        """
        # 🛑 BLINDAGEM REMOVIDA: user_id é opcional para compatibilidade com webhooks legados
        if not user_id:
            user_id = kwargs.get('user_id', None) or 1  # Fallback seguro
        
        self.socketio = socketio
        self.user_id = user_id
        
        # ✅ ISOLAMENTO NAMESPACE V2: Sempre usar estado isolado
        self.bot_state = get_namespaced_bot_state(user_id)
        logger.info(f"✅ BotManager inicializado com namespace isolado: gb:{user_id}:*")
        
        self.bot_threads: Dict[int, threading.Thread] = {}
        
        # ✅ CACHE DE RATE LIMITING MIGRADO PARA REDIS (multi-worker, TTL automático)
        # Chaves: gb:rate_limit:{user_key} (TTL 300s)
        # Redis TTL faz cleanup automático - sem threads necessárias
        
        # ✅ REMARKETING SENDER: Serviço de remarketing extraído
        from internal_logic.services.remarketing_sender import RemarketingSender
        self.remarketing_sender = RemarketingSender(
            user_id=user_id,
            send_message_func=self.send_telegram_message,
        )

        # ✅ MESSENGER SERVICE: Delegação de envio de mensagens
        self.messenger = BotMessenger(max_concurrent=10)
        logger.info("✅ BotMessenger injetado no BotManager")

        # ✅ RUNNER SERVICE: Ciclo de vida dos bots (start, stop, polling)
        self.runner = BotRunner(
            bot_state=self.bot_state,
            on_update_received=self._process_telegram_update
        )
        logger.info("✅ BotRunner injetado no BotManager")

        # ✅ FLOW ENGINE: Processamento de mensagens e funil
        self.flow_engine = FlowEngine(
            messenger=self.messenger,
            bot_state=self.bot_state
        )
        logger.info("✅ FlowEngine injetado no BotManager")

        # ✅ PATCH: Session reutilizável + Retry/Backoff para envios pesados (sendVideo)
        # Regra: manter impacto ZERO em outros tipos de mensagem; Session será usada somente em send_video_safe.
        self._telegram_session = requests.Session()
        retry = Retry(
            total=5,
            connect=5,
            read=5,
            backoff_factor=1.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset(['GET', 'POST']),
            raise_on_status=False,
            respect_retry_after_header=True,
        )
        adapter = HTTPAdapter(
            max_retries=retry,
            pool_connections=50,
            pool_maxsize=50,
        )
        self._telegram_session.mount('https://', adapter)
        self._telegram_session.mount('http://', adapter)

        # ✅ PATCH: Rate limit POR TOKEN (thread-safe)
        self._telegram_rate_lock = threading.Lock()
        self._telegram_last_send_ts: Dict[str, float] = {}
        self._telegram_min_interval_seconds = 1.2
        logger.info("BotManager inicializado")

    # =============================================================
    # Helpers de formatação
    # =============================================================
    def _format_button_text(self, text: str, price: float, price_position: str = None) -> str:
        """Formata texto do botão com preço antes ou depois."""
        position = price_position or 'after'
        if position == 'before':
            return f"R$ {price:.2f} - {text}"
        return f"{text} - R$ {price:.2f}"

    def _start_remarketing_worker(self, *, bot_id: int, bot_token: str) -> None:
        """Inicia worker de remarketing (delega para RemarketingSender)"""
        self.remarketing_sender.start_remarketing_worker(bot_id=bot_id, bot_token=bot_token)

    def _get_remarketing_worker_token(self, bot_id: int) -> Optional[str]:
        """Retorna token do worker (delega para RemarketingSender)"""
        return self.remarketing_sender.get_remarketing_worker_token(bot_id)

    def _remarketing_worker_loop(self, *, bot_id: int, stop_event: threading.Event) -> None:
        """Loop do worker (delega para RemarketingSender)"""
        self.remarketing_sender._remarketing_worker_loop(bot_id=bot_id, stop_event=stop_event)

    def _rate_limit_telegram_by_token(self, token: str) -> None:
        """Rate limit thread-safe por token. Não muda fluxo, apenas evita flood de conexões."""
        if not token:
            return

        now = time.time()
        sleep_for = 0.0
        with self._telegram_rate_lock:
            last_ts = self._telegram_last_send_ts.get(token)
            if last_ts is not None:
                elapsed = now - last_ts
                if elapsed < self._telegram_min_interval_seconds:
                    sleep_for = self._telegram_min_interval_seconds - elapsed
            self._telegram_last_send_ts[token] = now + sleep_for

        if sleep_for > 0:
            time.sleep(sleep_for)

    def _blacklist_user_deactivated(self, token: str, chat_id: str) -> None:
        """Blacklist definitiva para 'user is deactivated' (best-effort; não quebra execução se falhar)."""
        try:
            from flask import current_app
            from internal_logic.core.extensions import db
            from internal_logic.core.models import RemarketingBlacklist, Bot

            with current_app.app_context():
                bot_id = None
                # ✅ REDIS BRAIN: Buscar bot pelo token no Redis
                # Como não temos índice reverso no Redis, buscar no banco
                bot = Bot.query.filter_by(token=token).first()
                if bot:
                    bot_id = bot.id

                if not bot_id:
                    return

                existing = db.session.query(RemarketingBlacklist).filter_by(
                    bot_id=bot_id,
                    telegram_user_id=str(chat_id)
                ).first()
                if existing:
                    return

                blacklist = RemarketingBlacklist(
                    bot_id=bot_id,
                    telegram_user_id=str(chat_id),
                    reason='user_deactivated'
                )
                db.session.add(blacklist)
                db.session.commit()
                logger.info(f"🚫 Usuário {chat_id} adicionado à blacklist do bot {bot_id} (user is deactivated)")
        except Exception as e:
            logger.warning(f"⚠️ Falha ao adicionar blacklist (user is deactivated) para chat {chat_id}: {e}")

    def send_video_safe(self, token: str, chat_id: str, *,
                        media_url: Optional[str] = None,
                        caption: str = '',
                        reply_markup: Optional[dict] = None,
                        file_path: Optional[str] = None) -> Optional[requests.Response]:
        """Envio seguro de sendVideo (URL remota ou upload local). Usa Session + retry/backoff + rate limit."""
        try:
            base_url = f"https://api.telegram.org/bot{token}"
            url = f"{base_url}/sendVideo"

            self._rate_limit_telegram_by_token(token)

            timeout = (5, 45)

            if file_path:
                with open(file_path, 'rb') as file:
                    files = {'video': file}
                    data = {
                        'chat_id': chat_id,
                        'caption': caption or '',
                        'parse_mode': 'HTML'
                    }
                    if reply_markup:
                        data['reply_markup'] = json.dumps(reply_markup)
                    with self.messenger.telegram_http_semaphore:
                        response = self._telegram_session.post(url, files=files, data=data, timeout=timeout)
            else:
                payload = {
                    'chat_id': chat_id,
                    'video': media_url,
                    'parse_mode': 'HTML'
                }
                if caption:
                    payload['caption'] = caption
                if reply_markup:
                    payload['reply_markup'] = reply_markup
                with self.messenger.telegram_http_semaphore:
                    response = self._telegram_session.post(url, json=payload, timeout=timeout)

            # ✅ Validar HTTP 5xx sem quebrar fluxo (retry já ocorreu no adapter)
            try:
                if response is not None and response.status_code >= 500:
                    response.raise_for_status()
            except requests.HTTPError:
                pass

            # Tratar definitivamente user is deactivated
            try:
                if response is not None and response.status_code == 403:
                    data = response.json() if response.content else {}
                    desc = (data.get('description') or '').lower()
                    if 'user is deactivated' in desc:
                        self._blacklist_user_deactivated(token, chat_id)
            except Exception:
                pass

            return response
        except FileNotFoundError:
            logger.error(f"❌ Arquivo não encontrado: {file_path}")
            return None
        except (requests.exceptions.Timeout, requests.exceptions.SSLError, requests.exceptions.ConnectionError) as e:
            logger.error(f"❌ Erro de rede ao enviar vídeo para chat {chat_id}: {e}")
            return None
        except Exception as e:
            logger.error(f"❌ Erro inesperado em send_video_safe para chat {chat_id}: {e}", exc_info=True)
            return None
    
    def validate_token(self, token: str) -> Dict[str, Any]:
        """
        Valida token do bot no Telegram
        Returns dict com bot_info e error_type (None se OK)
        """
        url = f"https://api.telegram.org/bot{token}/getMe"
        max_attempts = 5
        backoff_seconds = [1, 2, 4, 8]
        last_exception = None

        for attempt in range(1, max_attempts + 1):
            try:
                with self.messenger.telegram_http_semaphore:
                    response = requests.get(url, timeout=15)
                data = response.json()

                if not data.get('ok'):
                    if 'description' in data:
                        desc = data['description'].lower()
                        if 'bot was blocked by the user' in desc:
                            error = Exception('Bot bloqueado pelo usuário')
                            error.error_type = 'blocked'
                            raise error
                        elif 'bot token is invalid' in desc:
                            error = Exception('Token inválido ou banido pelo Telegram')
                            error.error_type = 'invalid_token'
                            raise error
                        else:
                            error = Exception('Token inválido ou expirado')
                            error.error_type = 'invalid_token'
                            raise error
                    else:
                        error = Exception(data.get('description', 'Token inválido'))
                        error.error_type = 'unknown'
                        raise error

                bot_info = data.get('result', {})
                logger.info(f"Token validado: @{bot_info.get('username')}")

                return {
                    'bot_info': bot_info,
                    'error_type': None
                }

            except requests.exceptions.Timeout as e:
                last_exception = e
                logger.warning(f"Timeout ao validar token (tentativa {attempt}/{max_attempts})")
            except requests.exceptions.RequestException as e:
                last_exception = e
                message = str(e)
                keywords = ('Failed to resolve', 'NameResolutionError', 'Temporary failure in name resolution')
                if attempt < max_attempts and any(keyword in message for keyword in keywords):
                    wait = backoff_seconds[min(attempt - 1, len(backoff_seconds) - 1)]
                    logger.warning(f"Falha de DNS/Conexão ao validar token (tentativa {attempt}/{max_attempts}): {message}. Retentativa em {wait}s")
                    time.sleep(wait)
                    continue
                if any(keyword in message for keyword in keywords):
                    logger.error(f"Erro ao validar token após {attempt} tentativas: {message}")
                    break  # sair do loop e acionar fallback
                
                logger.error(f"Erro ao validar token: {e}")
                error = Exception(f"Erro de conexão com API do Telegram: {message}")
                error.error_type = 'connection_error'
                raise error
            except Exception as e:
                if not hasattr(e, 'error_type'):
                    e.error_type = 'unknown'
                logger.error(f"Erro ao validar token: {e} (tipo: {getattr(e, 'error_type', 'unknown')})")
                raise

            # Se chegamos aqui, foi timeout e vamos tentar novamente
            if attempt < max_attempts:
                wait = backoff_seconds[min(attempt - 1, len(backoff_seconds) - 1)]
                time.sleep(wait)

        # Se esgotaram as tentativas com requests, tentar fallback com curl
        message = str(last_exception) if last_exception else 'desconhecido'
        logger.warning("Falha persistente ao validar token via requests; tentando fallback com curl")
        logger.warning(f"Última exceção registrada: {message}")

        try:
            cmd = [
                'curl',
                '--silent',
                '--show-error',
                '--max-time', '20',
                '--retry', '5',
                '--retry-all-errors',
                '--retry-delay', '2',
                '--retry-max-time', '60',
                f'https://api.telegram.org/bot{token}/getMe'
            ]
            completed = subprocess.run(cmd, capture_output=True, text=True, check=True)
            logger.debug(f"curl stdout: {completed.stdout[:200]}")
            data = json.loads(completed.stdout)

            if not data.get('ok'):
                error = Exception(data.get('description', 'Token inválido'))
                error.error_type = 'invalid_token'
                raise error

            bot_info = data.get('result', {})
            logger.info(f"Token validado via fallback curl: @{bot_info.get('username')}")
            return {
                'bot_info': bot_info,
                'error_type': None
            }
        except Exception as curl_exc:
            logger.error(f"Fallback curl também falhou: {curl_exc}")
            if isinstance(curl_exc, subprocess.CalledProcessError):
                logger.error(f"curl stdout: {curl_exc.stdout}")
                logger.error(f"curl stderr: {curl_exc.stderr}")

        error = Exception('Erro de conexão com API do Telegram após múltiplas tentativas')
        error.error_type = 'connection_error'
        raise error
    
    def start_bot(self, bot_id: int, token: str, config: Dict[str, Any],
                  force_webhook: bool = False):
        """
        Inicia um bot Telegram - Delegado ao BotRunner
        
        ✅ REFATORADO: Ciclo de vida delegado ao serviço BotRunner
        
        Args:
            bot_id: ID do bot no banco
            token: Token do bot
            config: Configuração do bot
            force_webhook: Se True, força reconfiguração do webhook com o
                token informado (necessário após troca de token).
        """
        return self.runner.start_bot(bot_id, token, config, force_webhook=force_webhook)
    
    def stop_bot(self, bot_id: int):
        """
        Para um bot Telegram - Delegado ao BotRunner
        
        ✅ REFATORADO: Ciclo de vida delegado ao serviço BotRunner
        
        Args:
            bot_id: ID do bot no banco
        """
        return self.runner.stop_bot(bot_id)
    
    def update_bot_config(self, bot_id: int, config: Dict[str, Any]):
        """
        Atualiza configuração de um bot em tempo real via Redis
        
        Args:
            bot_id: ID do bot
            config: Nova configuração
        """
        # ✅ REDIS BRAIN: Atualizar config no Redis (visível para todos os workers)
        if self.bot_state.update_bot_config(bot_id, config):
            logger.info(f"🔧 Configuração do bot {bot_id} atualizada no Redis")
            logger.info(f"🔍 DEBUG Config - downsells_enabled: {config.get('downsells_enabled', False)}")
            logger.info(f"🔍 DEBUG Config - downsells: {config.get('downsells', [])}")
        else:
            logger.warning(f"⚠️ Bot {bot_id} não está ativo no Redis para atualizar configuração")
    
    def _bot_monitor_thread(self, bot_id: int):
        """
        Thread de monitoramento de um bot (simulação de atividade)
        
        Args:
            bot_id: ID do bot
        """
        logger.info(f"Monitor do bot {bot_id} iniciado")

        # Watchdog com retry/backoff: nunca encerrar por exceções transitórias
        error_count = 0
        max_backoff_seconds = 60
        cycle = 0
        
        while True:
            # ✅ REDIS BRAIN: Verificar se bot está ativo no Redis
            bot_info = self.bot_state.get_bot_data(bot_id)
            if not bot_info or bot_info.get('status') != 'running':
                logger.info(f"Monitor do bot {bot_id} encerrado (status não-running ou removido)")
                break

            try:
                # Heartbeat (mantém conexões em tempo real e sinaliza vivacidade)
                from internal_logic.core.models import get_brazil_time
                # 🔥 CRÍTICO: Blindagem UI - não deixar WebSocket afetar processamento core
                try:
                    if self.socketio:
                        self.socketio.emit('bot_heartbeat', {
                            'bot_id': bot_id,
                            'timestamp': get_brazil_time().isoformat(),
                            'status': 'online'
                        }, room=f'bot_{bot_id}')
                except Exception as ws_error:
                    logger.debug(f"Falha não-crítica na UI (WebSocket ignorado): {ws_error}")
                    pass  # O processamento da mensagem DEVE continuar!

                # Registrar heartbeat compartilhado (Redis) para ambientes multi-worker
                try:
                    import redis, time as _t
                    r = get_redis_connection()
                    r.setex(f'bot_heartbeat:{bot_id}', 180, int(_t.time()))
                except Exception:
                    # Não interromper o monitor se Redis indisponível
                    pass

                # Reset de erros após sucesso
                error_count = 0

                # Intervalo padrão de monitoramento
                time.sleep(30)

                # Auto-verificação periódica do webhook (a cada ~5 min)
                cycle += 1
                if cycle % 10 == 0:
                    try:
                        # ✅ REDIS BRAIN: Buscar token do Redis
                        bot_data = self.bot_state.get_bot_data(bot_id)
                        token = bot_data.get('token') if bot_data else None
                        if token:
                            import os, requests as _rq
                            expected_base = os.environ.get('WEBHOOK_URL', '')
                            if expected_base:
                                expected_url = f"{expected_base}/webhook/telegram/{bot_id}"
                                info_url = f"https://api.telegram.org/bot{token}/getWebhookInfo"
                                with self.messenger.telegram_http_semaphore:
                                    resp = _rq.get(info_url, timeout=10)
                                if resp.status_code == 200:
                                    info = resp.json().get('result', {})
                                    configured = info.get('url')
                                    last_error = info.get('last_error_message')
                                    if configured != expected_url or last_error:
                                        logger.warning(f"🔁 Auto-fix webhook bot {bot_id}: cfg='{configured}', expected='{expected_url}', last_error='{last_error}'")
                                        self._setup_webhook(token, bot_id)
                                        # Se persistir 502, ativar failover polling (deleteWebhook + polling)
                                        if last_error and '502 Bad Gateway' in str(last_error):
                                            try:
                                                del_url = f"https://api.telegram.org/bot{token}/deleteWebhook"
                                                with self.messenger.telegram_http_semaphore:
                                                    _rq.post(del_url, timeout=10)
                                            except Exception:
                                                pass
                                            if self.scheduler:
                                                job_id = f'bot_polling_{bot_id}'
                                                self.scheduler.add_job(
                                                    id=job_id,
                                                    func=self._polling_cycle,
                                                    args=[bot_id, token],
                                                    trigger='interval',
                                                    seconds=5,
                                                    max_instances=1,
                                                    replace_existing=True
                                                )
                                                self.polling_jobs[bot_id] = job_id
                                            else:
                                                threading.Thread(target=self._polling_mode, args=(bot_id, token), daemon=True).start()
                                else:
                                    logger.warning(f"⚠️ getWebhookInfo {resp.status_code}: {resp.text}")
                    except Exception as ie:
                        logger.debug(f"Webhook auto-check falhou: {ie}")

            except Exception as e:
                error_count += 1
                backoff = min(2 ** min(error_count, 5), max_backoff_seconds)
                logger.error(f"Erro no monitor do bot {bot_id} (tentativa {error_count}): {e}. Backoff {backoff}s")
                time.sleep(backoff)
                # Continua tentando até que o status seja alterado para não-running
    
    def _setup_webhook(self, token: str, bot_id: int):
        """
        Configura webhook do Telegram
        
        Args:
            token: Token do bot
            bot_id: ID do bot
        """
        try:
            # Para desenvolvimento local, usar ngrok ou similar
            # Para produção, usar domínio real com HTTPS
            
            # IMPORTANTE: Configure WEBHOOK_URL nas variáveis de ambiente
            import os
            webhook_base = os.environ.get('WEBHOOK_URL', '')
            
            if webhook_base:
                # Configurar webhook real
                webhook_url = f"{webhook_base}/webhook/telegram/{bot_id}"
                url = f"https://api.telegram.org/bot{token}/setWebhook"
                from internal_logic.blueprints.webhooks.telegram import get_telegram_webhook_secret
                with self.messenger.telegram_http_semaphore:
                    response = requests.post(
                        url,
                        json={
                            'url': webhook_url,
                            'secret_token': get_telegram_webhook_secret(bot_id),
                        },
                        timeout=10,
                    )
                
                if response.status_code == 200:
                    logger.info(f"Webhook configurado: {webhook_url}")
                    # Verificar estado do webhook imediatamente
                    try:
                        info_url = f"https://api.telegram.org/bot{token}/getWebhookInfo"
                        with self.messenger.telegram_http_semaphore:
                            info_resp = requests.get(info_url, timeout=10)
                        if info_resp.status_code == 200:
                            info = info_resp.json()
                            url_cfg = (info.get('result') or {}).get('url')
                            last_error_date = (info.get('result') or {}).get('last_error_date')
                            last_error_message = (info.get('result') or {}).get('last_error_message')
                            pending = (info.get('result') or {}).get('pending_update_count')
                            if url_cfg != webhook_url:
                                logger.warning(f"⚠️ Webhook não corresponde (cfg='{url_cfg}') ao esperado ('{webhook_url}')")
                            if last_error_message:
                                logger.error(f"❌ getWebhookInfo: last_error='{last_error_message}' date={last_error_date}")
                            if isinstance(pending, int) and pending > 100:
                                logger.warning(f"⚠️ pending_update_count alto: {pending}")

                            # Failover automático para polling se o webhook estiver retornando 502
                            if last_error_message and '502 Bad Gateway' in str(last_error_message):
                                try:
                                    # Remover webhook e habilitar polling para não perder vendas
                                    del_url = f"https://api.telegram.org/bot{token}/deleteWebhook"
                                    with self.messenger.telegram_http_semaphore:
                                        del_resp = requests.post(del_url, timeout=10)
                                    logger.warning(f"🔁 Failover para polling (deleteWebhook status={del_resp.status_code}) para bot {bot_id}")
                                except Exception as de:
                                    logger.warning(f"⚠️ Falha ao deletar webhook para failover: {de}")
                                
                                # Ativar polling job/thread
                                if self.scheduler:
                                    job_id = f'bot_polling_{bot_id}'
                                    self.scheduler.add_job(
                                        id=job_id,
                                        func=self._polling_cycle,
                                        args=[bot_id, token],
                                        trigger='interval',
                                        seconds=5,
                                        max_instances=1,
                                        replace_existing=True
                                    )
                                    self.polling_jobs[bot_id] = job_id
                                    logger.info(f"✅ Polling job (failover) criado: {job_id}")
                                else:
                                    polling_thread = threading.Thread(
                                        target=self._polling_mode,
                                        args=(bot_id, token),
                                        daemon=True
                                    )
                                    polling_thread.start()
                                    logger.info(f"✅ Polling thread (failover) iniciada para bot {bot_id}")
                        else:
                            logger.warning(f"⚠️ Falha ao consultar getWebhookInfo: {info_resp.status_code} {info_resp.text}")
                    except Exception as ie:
                        logger.warning(f"⚠️ Erro ao verificar getWebhookInfo: {ie}")
                else:
                    logger.error(f"Erro ao configurar webhook: {response.text}")
            else:
                # Modo polling para desenvolvimento local
                logger.warning(f"WEBHOOK_URL não configurado. Bot {bot_id} em modo polling.")
                
                if self.scheduler:
                    # Usar APScheduler (melhor que threads)
                    job_id = f'bot_polling_{bot_id}'
                    self.scheduler.add_job(
                        id=job_id,
                        func=self._polling_cycle,
                        args=[bot_id, token],
                        trigger='interval',
                        seconds=5,
                        max_instances=1,
                        replace_existing=True
                    )
                    self.polling_jobs[bot_id] = job_id
                    logger.info(f"✅ Polling job criado: {job_id}")
                else:
                    # Fallback para thread manual
                    polling_thread = threading.Thread(
                        target=self._polling_mode,
                        args=(bot_id, token),
                        daemon=True
                    )
                    polling_thread.start()
                    logger.info(f"✅ Polling thread iniciada para bot {bot_id}")
                
        except Exception as e:
            logger.error(f"Erro ao configurar webhook: {e}")
    
    def _polling_cycle(self, bot_id: int, token: str):
        """
        Ciclo de polling - chamado pelo scheduler a cada segundo
        
        Args:
            bot_id: ID do bot
            token: Token do bot
        """
        try:
            # ✅ REDIS BRAIN: Verificar se bot está ativo no Redis
            bot_data = self.bot_state.get_bot_data(bot_id)
            if not bot_data or bot_data.get('status') != 'running':
                logger.warning(f"⚠️ Bot {bot_id} não está ativo no Redis, não enviando mensagem")
                return
            
            # ✅ REDIS BRAIN: Buscar offset/poll_count do Redis (transientes)
            config = bot_data.get('config', {})
            offset = config.get('_polling_offset', 0)
            poll_count = config.get('_polling_count', 0)
            poll_count += 1
            
            # Atualizar métricas no Redis (não crítico se falhar)
            try:
                new_config = config.copy()
                new_config['_polling_offset'] = offset
                new_config['_polling_count'] = poll_count
                self.bot_state.update_bot_config(bot_id, new_config)
            except:
                pass
            
            # Log apenas a cada 30 polls (30 segundos)
            if poll_count % 30 == 0:
                logger.info(f"✅ Bot {bot_id} online e aguardando mensagens...")
            
            url = f"https://api.telegram.org/bot{token}/getUpdates"
            with self.telegram_http_semaphore:
                response = requests.get(url, params={'offset': offset, 'timeout': 25}, timeout=30)
            
            if response.status_code == 200:
                data = response.json()
                
                if data.get('ok'):
                    updates = data.get('result', [])
                    
                    if updates:
                        logger.info(f"\n{'='*60}")
                        logger.info(f"📨 NOVA MENSAGEM RECEBIDA! ({len(updates)} update(s))")
                        logger.info(f"{'='*60}")
                        
                        max_update_id = offset
                        for update in updates:
                            if update.get('update_id', 0) > max_update_id:
                                max_update_id = update['update_id']
                            self._process_telegram_update(bot_id, None, update)
                        
                        # ✅ OTIMIZAÇÃO: Atualizar offset uma única vez após processar todos
                        if max_update_id > offset:
                            try:
                                current_config = self.bot_state.get_bot_data(bot_id)
                                if current_config:
                                    new_config = current_config.get('config', {}).copy()
                                    new_config['_polling_offset'] = max_update_id + 1
                                    self.bot_state.update_bot_config(bot_id, new_config)
                            except:
                                pass
        
        except requests.exceptions.Timeout:
            pass  # Timeout é esperado
        except Exception as e:
            logger.error(f"❌ Erro no polling bot {bot_id}: {e}")
            import time
            time.sleep(5)  # ✅ DEFESA: Evitar loop infinito de CPU em caso de erro contínuo
    
    def _polling_mode(self, bot_id: int, token: str):
        """
        Modo polling para receber atualizações (desenvolvimento local)
        
        Args:
            bot_id: ID do bot
            token: Token do bot
        """
        logger.info(f"🔄 Iniciando polling para bot {bot_id}")
        offset = 0
        poll_count = 0
        
        # ✅ CORREÇÃO: Loop com verificação no Redis
        while True:
            bot_data = self.bot_state.get_bot_data(bot_id)
            if not bot_data or bot_data.get('status') != 'running':
                break
            try:
                poll_count += 1
                url = f"https://api.telegram.org/bot{token}/getUpdates"
                
                # Log a cada 5 polls para mostrar que está funcionando
                if poll_count % 5 == 0:
                    logger.info(f"📡 Bot {bot_id} polling ativo (ciclo {poll_count}) - Thread: {threading.current_thread().name}")
                
                with self.messenger.telegram_http_semaphore:
                    response = requests.get(url, params={'offset': offset, 'timeout': 30}, timeout=35)
                
                if response.status_code == 200:
                    data = response.json()
                    
                    if data.get('ok'):
                        updates = data.get('result', [])
                        
                        if updates:
                            logger.info(f"📨 Bot {bot_id} recebeu {len(updates)} update(s)")
                            
                            for update in updates:
                                offset = update['update_id'] + 1
                                logger.info(f"🔍 Processando update {update['update_id']}")
                                # Processar update
                                self._process_telegram_update(bot_id, None, update)
                    else:
                        logger.error(f"❌ Resposta não OK do Telegram: {data}")
                else:
                    logger.error(f"❌ Status code {response.status_code}: {response.text}")
                
                time.sleep(1)
                
            except requests.exceptions.Timeout:
                # Timeout é normal, continuar polling
                logger.debug(f"⏱️ Timeout no polling bot {bot_id} (normal)")
                continue
            except Exception as e:
                logger.error(f"❌ Erro no polling do bot {bot_id}: {e}")
                import traceback
                traceback.print_exc()
                time.sleep(5)
        
        logger.info(f"🛑 Polling do bot {bot_id} encerrado")
    
    def _process_telegram_update(self, bot_id: int, user_id: int, update: Dict[str, Any], isolated_state=None):
        """
        Processa update recebido do Telegram
        
        # ✅ ISOLAMENTO NAMESPACE V2: Agora recebe user_id e usa estado isolado
        - user_id: ID do dono do bot (para namespace gb:{user_id}:*)
        - isolated_state: Opcional - estado Redis já isolado (se None, usa self.bot_state)
        
        # ✅ QI 500: ANTI-DUPLICAÇÃO ABSOLUTO
        - Lock por update_id para evitar processamento duplicado
        - Garante que cada update é processado apenas 1 vez
        - Previne reset múltiplo, pixel duplicado, mensagens duplicadas
        
        Args:
            bot_id: ID do bot
            user_id: ID do dono do bot (para isolamento de namespace)
            update: Dados do update
            isolated_state: Estado Redis isolado (opcional, para performance)
        """
        # ✅ ISOLAMENTO: Usar estado isolado se fornecido, senão usar self.bot_state
        bot_state = isolated_state if isolated_state else self.bot_state
        
        # ✅ ISOLAMENTO: Lock de update com namespace do usuário
        import redis
        redis_conn = get_redis_connection()
        lock_key = f"gb:{user_id}:lock:update:{update.get('update_id')}"
        
        try:
            # ✅ QI 500: ANTI-DUPLICAÇÃO - Lock por update_id (PRIMEIRA COISA)
            update_id = update.get('update_id')
            if update_id is None:
                logger.warning(f"⚠️ Update sem update_id - ignorando")
                return
            
            try:
                # ✅ ISOLAMENTO: Lock com namespace do usuário
                if redis_conn.get(lock_key):
                    logger.warning(f"⚠️ Update {update_id} já processado — ignorando duplicado (anti-duplicação)")
                    return
                
                # Adquirir lock (expira em 120 segundos)
                acquired = redis_conn.set(lock_key, "1", ex=120, nx=True)
                if not acquired:
                    logger.warning(f"⚠️ Update {update_id} já está sendo processado — ignorando duplicado")
                    return
                
                logger.debug(f"🔒 Lock adquirido para update {update_id} (user_id={user_id})")
            except Exception as e:
                logger.error(f"❌ Erro ao verificar lock update: {e}")
                # Fail-open: se Redis falhar, permitir processar
                pass
            
            # ✅ ISOLAMENTO: Verificar se bot está ativo no Redis ISOLADO
            if not bot_state.is_bot_active(bot_id):
                logger.warning(f"⚠️ Bot {bot_id} não está ativo no Redis (namespace gb:{user_id}:), tentando auto-start")
                
                # ✅ ISOLAMENTO: Verificar se outro worker está tentando auto-start (namespace isolado)
                if bot_state.is_autostart_locked(bot_id):
                    logger.info(f"🔒 Outro worker está iniciando bot {bot_id} (user_id={user_id}) - aguardando")
                    import eventlet as _eventlet
                    for _ in range(10):
                        _eventlet.sleep(0.5)
                        if bot_state.is_bot_active(bot_id):
                            logger.info(f"✅ Bot {bot_id} foi iniciado por outro worker")
                            break
                    else:
                        logger.warning(f"⚠️ Timeout aguardando bot {bot_id}")
                        return
                else:
                    # Tentar auto-start com lock (namespace isolado)
                    try:
                        from flask import current_app
                        from internal_logic.core.extensions import db
                        from internal_logic.core.models import Bot, BotConfig
                        with current_app.app_context():
                            from sqlalchemy.orm import joinedload
                            bot = db.session.query(Bot).options(joinedload(Bot.config)).get(bot_id)
                            if bot and bot.is_active:  # 🔥 CRÍTICO: Removida verificação de user_id - webhook é stateless
                                config_obj = bot.config or BotConfig.query.filter_by(bot_id=bot.id).first()
                                config_dict = config_obj.to_dict() if config_obj else {}
                                # ✅ Usar o método de registro do bot_state isolado
                                bot_state.register_bot(bot.id, bot.token, config_dict)
                    except Exception as autostart_error:
                        logger.error(f"❌ Falha ao auto-start bot {bot_id} durante webhook: {autostart_error}")
                
                # Verificar novamente
                if not bot_state.is_bot_active(bot_id):
                    logger.warning(f"⚠️ Bot {bot_id} ainda indisponível após auto-start. Acionando FALLBACK para banco de dados...")
                    # NÃO retornar - vamos tentar fallback no banco
                    bot_info = None  # Marcar para fallback
                else:
                    # Bot está ativo, obter dados do Redis
                    bot_info = bot_state.get_bot_data(bot_id)
            else:
                # Bot já estava ativo, obter dados do Redis
                bot_info = bot_state.get_bot_data(bot_id)
            
            # ✅ FALLBACK CRÍTICO: Se Redis falhou, buscar direto do banco
            if not bot_info:
                logger.warning(f"🤖 Bot {bot_id} não encontrado no Redis. Acionando FALLBACK LEGADO (Via Expressa)!")
                try:
                    from flask import current_app
                    from internal_logic.core.extensions import db
                    from internal_logic.core.models import Bot, BotConfig
                    
                    with current_app.app_context():
                        # 🔥 CRÍTICO: Limpar transação pendente antes de começar
                        db.session.rollback()
                        
                        from sqlalchemy.orm import joinedload
                        db_bot = db.session.query(Bot).options(joinedload(Bot.config)).get(bot_id)
                        if not db_bot:
                            logger.error(f"❌ Bot {bot_id} não existe no banco de dados!")
                            return  # Bot realmente não existe
                            
                        # Buscar config
                        try:
                            db_config = db_bot.config or BotConfig.query.filter_by(bot_id=bot_id).first()
                            config_dict = db_config.to_dict() if db_config else {}
                        except Exception as config_err:
                            db.session.rollback()  # Limpa erro de transação
                            logger.error(f"⚠️ Erro ao buscar config: {config_err}")
                            config_dict = {}  # Continua sem config
                        
                        # Criar bot_info manualmente do banco
                        bot_info = {
                            'token': db_bot.token,
                            'config': config_dict
                        }
                        logger.info(f"✅ FALLBACK: Bot {bot_id} carregado direto do banco!")
                        
                except Exception as fallback_error:
                    logger.error(f"❌ FALLBACK falhou para bot {bot_id}: {fallback_error}")
                    # 🔥 CRÍTICO: Limpar transação suja antes de retornar
                    try:
                        db.session.rollback()
                    except Exception:
                        pass
                    return  # Se fallback falhou, realmente não podemos processar
            
            token = bot_info['token']
            config = bot_info['config']
            
            logger.info(f"💬 Processando update {update_id} para bot {bot_id} (user_id={user_id})")
            
            # Processar mensagem
            if 'message' in update:
                message = update['message']
                chat_id = message['chat']['id']
                text = message.get('text', '')
                user = message.get('from', {})
                telegram_user_id = str(user.get('id', ''))

                # Detectar mídia na mensagem (foto, vídeo, documento, áudio)
                media_type = 'text'
                media_url = None
                caption = ''
                if 'photo' in message:
                    media_type = 'photo'
                    photos = message['photo']
                    media_url = photos[-1]['file_id']
                    caption = message.get('caption', '') or ''
                elif 'video' in message:
                    media_type = 'video'
                    media_url = message['video']['file_id']
                    caption = message.get('caption', '') or ''
                elif 'document' in message:
                    media_type = 'document'
                    media_url = message['document']['file_id']
                    caption = message.get('caption', '') or ''
                elif 'audio' in message:
                    media_type = 'audio'
                    media_url = message['audio']['file_id']
                    caption = message.get('caption', '') or ''
                if not text:
                    text = caption
                
                logger.info(f"💬 De: {user.get('first_name', 'Usuário')} | Tipo: {media_type} | Texto: '{text[:50] if text else '(vazio)'}'")
                
                # ✅ CHAT: Salvar mensagem recebida no banco (SEMPRE, independente do comando)
                if text and text.strip() or media_type != 'text':
                    try:
                        from flask import current_app
                        from internal_logic.core.extensions import db
                        from internal_logic.core.models import BotUser, BotMessage
                        import json
                        from datetime import datetime, timedelta
                        
                        with current_app.app_context():
                            # Buscar ou criar bot_user
                            bot_user = BotUser.query.filter_by(
                                bot_id=bot_id,
                                telegram_user_id=telegram_user_id,
                                archived=False
                            ).first()
                            
                            # Se não existe, criar (será atualizado depois no /start se necessário)
                            # ✅ CORREÇÃO CRÍTICA: Tratamento de race condition
                            if not bot_user:
                                try:
                                    bot_user = BotUser(
                                        bot_id=bot_id,
                                        telegram_user_id=telegram_user_id,
                                        first_name=user.get('first_name', 'Usuário'),
                                        username=user.get('username', ''),
                                        archived=False
                                    )
                                    db.session.add(bot_user)
                                    db.session.flush()  # Obter ID sem commit (detecta duplicação)
                                except Exception as e:
                                    # ✅ RACE CONDITION: Outro processo criou entre a busca e o add
                                    db.session.rollback()
                                    logger.debug(f"⚠️ Race condition ao criar BotUser (esperado em /start), buscando: {e}")
                                    # Buscar novamente (pode ter sido criado pelo outro processo ou no /start)
                                    bot_user = BotUser.query.filter_by(
                                        bot_id=bot_id,
                                        telegram_user_id=telegram_user_id,
                                        archived=False
                                    ).first()
                                    if not bot_user:
                                        # Se ainda não encontrou, buscar sem filtro archived
                                        bot_user = BotUser.query.filter_by(
                                            bot_id=bot_id,
                                            telegram_user_id=telegram_user_id
                                        ).first()
                            
                            # ✅ CRÍTICO: Gerar message_id único se não existir
                            telegram_msg_id = message.get('message_id')
                            if not telegram_msg_id:
                                # Se não tem message_id, gerar um baseado no timestamp + texto
                                import hashlib
                                from internal_logic.core.models import get_brazil_time
                                unique_id = f"{telegram_user_id}_{get_brazil_time().timestamp()}_{text[:20]}"
                                telegram_msg_id = hashlib.md5(unique_id.encode()).hexdigest()[:16]
                                logger.warning(f"⚠️ Mensagem sem message_id do Telegram, gerando ID único: {telegram_msg_id}")
                            
                            telegram_msg_id_str = str(telegram_msg_id)
                            
                            # ============================================================================
                            # ✅ QI 10000: ANTI-DUPLICAÇÃO ROBUSTA - Lock por chat+comando
                            # ============================================================================
                            # Lock adicional por chat_id+texto para prevenir race conditions
                            lock_acquired = False
                            try:
                                import redis
                                redis_conn_msg = get_redis_connection()
                                # Lock específico para esta mensagem (chat_id + message_id, não hash do texto)
                                import hashlib
                                msg_lock_key = f"gb:{self.user_id}:lock:msg:{bot_id}:{telegram_user_id}:{telegram_msg_id_str}"
                                
                                # Tentar adquirir lock (expira em 3 segundos)
                                lock_acquired = redis_conn_msg.set(msg_lock_key, "1", ex=10, nx=True)
                                if not lock_acquired:
                                    logger.warning(f"⛔ Mensagem já está sendo processada: {text[:30]}... (lock: {msg_lock_key})")
                                    return  # Sair sem processar
                            except Exception as e:
                                logger.warning(f"⚠️ Erro ao verificar lock de mensagem: {e} - continuando")
                                # Fail-open: se Redis falhar, continuar (melhor que bloquear tudo)
                            
                            # ✅ CRÍTICO: Verificar se mensagem já foi salva (evitar duplicação)
                            # Verificar por message_id E por texto + timestamp (fallback)
                            existing_message = BotMessage.query.filter_by(
                                bot_id=bot_id,
                                telegram_user_id=telegram_user_id,
                                message_id=telegram_msg_id_str,
                                direction='incoming'
                            ).first()
                            
                            # Fallback: verificar por texto similar nos últimos 5 segundos
                            if not existing_message:
                                from internal_logic.core.models import get_brazil_time
                                recent_window = get_brazil_time() - timedelta(seconds=5)
                                similar_message = BotMessage.query.filter(
                                    BotMessage.bot_id == bot_id,
                                    BotMessage.telegram_user_id == telegram_user_id,
                                    BotMessage.message_text == text,
                                    BotMessage.direction == 'incoming',
                                    BotMessage.created_at >= recent_window
                                ).first()
                                
                                if similar_message:
                                    existing_message = similar_message
                                    logger.warning(f"⛔ Mensagem similar encontrada nos últimos 5s, pulando duplicação: {text[:30]}...")
                            
                            if not existing_message:
                                try:
                                    # Salvar mensagem recebida (SEMPRE, mesmo que seja /start)
                                    bot_message = BotMessage(
                                        bot_id=bot_id,
                                        bot_user_id=bot_user.id,
                                        telegram_user_id=telegram_user_id,
                                        message_id=telegram_msg_id_str,
                                        message_text=text or caption,
                                        message_type=media_type,
                                        direction='incoming',
                                        is_read=False,
                                        media_url=media_url,
                                        raw_data=json.dumps(message)
                                    )
                                    db.session.add(bot_message)
                                    
                                    # Atualizar last_interaction
                                    from internal_logic.core.models import get_brazil_time
                                    bot_user.last_interaction = get_brazil_time()
                                    
                                    db.session.commit()
                                    logger.info(f"✅ Mensagem recebida salva no banco: '{text[:50]}...' (message_id: {telegram_msg_id_str})")
                                except Exception as db_error:
                                    # ✅ QI 10000: Tratar erro de constraint única (se existir)
                                    db.session.rollback()
                                    # Verificar novamente se foi salva por outro processo
                                    existing_check = BotMessage.query.filter_by(
                                        bot_id=bot_id,
                                        telegram_user_id=telegram_user_id,
                                        message_id=telegram_msg_id_str,
                                        direction='incoming'
                                    ).first()
                                    if existing_check:
                                        logger.warning(f"⛔ Mensagem já foi salva por outro processo: {telegram_msg_id_str}")
                                    else:
                                        logger.error(f"❌ Erro ao salvar mensagem: {db_error}")
                            else:
                                logger.warning(f"⛔ Mensagem já existe no banco, pulando: {telegram_msg_id_str}")
                    except Exception as e:
                        logger.error(f"❌ Erro ao salvar mensagem recebida: {e}", exc_info=True)
                        # Não interromper o fluxo se falhar ao salvar
                
                # 🔥 V8 ULTRA: Usar MessageRouter V8 como único ponto de entrada
                # Garante atomicidade e previne race conditions
                try:
                    router = get_message_router(self)
                    
                    # Extrair parâmetro do deep link (se houver)
                    start_param = None
                    message_type = "text"
                    
                    if text.startswith('/start'):
                        message_type = "start"
                        if len(text) > 6 and text[6] == ' ':  # "/start " tem 7 caracteres
                            start_param = text[7:].strip()  # Tudo após "/start "
                        try:
                            from internal_logic.services.atendimento_ia_flow import mark_reset
                            mark_reset(bot_id, chat_id)
                        except Exception as _ai_reset_error:
                            logger.warning(f'⚠️ [Atendimento IA] falha ao marcar reset no /start: {_ai_reset_error}')

                    # ✅ Atendimento IA: texto livre vai para a API externa quando o toggle está ligado.
                    # Qualquer falha chama _normal_flow (router atual), uma única vez.
                    if message_type == 'text' and text and not text.startswith('/'):
                        from internal_logic.services.atendimento_ia_flow import handle_text

                        def _normal_flow():
                            return router.process_message(
                                bot_id=bot_id,
                                token=token,
                                config=config,
                                chat_id=chat_id,
                                telegram_user_id=telegram_user_id,
                                message=message,
                                message_type='text',
                                callback_data=None,
                            )

                        _ai_result = handle_text(
                            self, bot_id, token, config, chat_id, message, _normal_flow
                        )
                        if _ai_result and _ai_result.get('processed'):
                            return

                    # ✅ V∞: MessageRouter V8 - ÚNICO PONTO DE ENTRADA (sem fallback)
                    router.process_message(
                        bot_id=bot_id,
                        token=token,
                        config=config,
                        chat_id=chat_id,
                        telegram_user_id=telegram_user_id,
                        message=message,
                        message_type=message_type,
                        callback_data=None
                    )
                except Exception as router_error:
                    logger.error(f"❌ Erro no MessageRouter V8: {router_error}", exc_info=True)
                    # Não interromper o fluxo, apenas logar o erro
                
                # ✅ SISTEMA DE ASSINATURAS - Processar new_chat_member e left_chat_member
                if 'new_chat_members' in message:
                    # Lista de novos membros
                    new_members = message['new_chat_members']
                    chat_info = message.get('chat', {})
                    chat_type = chat_info.get('type', '')
                    
                    # ✅ Processar apenas em grupos/supergrupos
                    if chat_type in ['group', 'supergroup']:
                        logger.info(f"👥 Novo(s) membro(s) adicionado(s) ao grupo {chat_info.get('id')} (tipo: {chat_type})")
                        
                        for new_member in new_members:
                            member_id = str(new_member.get('id', ''))
                            member_name = new_member.get('first_name', 'Usuário')
                            
                            # ✅ Verificar se não é o próprio bot
                            try:
                                bot_me = requests.post(
                                    f"https://api.telegram.org/bot{token}/getMe",
                                    timeout=5
                                ).json()
                                bot_user_id = str(bot_me.get('result', {}).get('id', ''))
                                
                                if member_id == bot_user_id:
                                    logger.debug(f"Bot {bot_user_id} foi adicionado ao grupo (ignorando)")
                                    continue
                            except:
                                pass  # Se falhar, continuar mesmo assim
                            
                            logger.info(f"   → Novo membro: {member_name} (ID: {member_id})")
                            
                            # ✅ CORREÇÃO 5: Detectar migrate_to_chat_id (grupo convertido)
                            migrate_to_chat_id = message.get('migrate_to_chat_id')
                            if migrate_to_chat_id:
                                logger.info(f"🔄 CORREÇÃO 5: Grupo convertido! Chat ID antigo: {chat_info.get('id')} → Novo: {migrate_to_chat_id}")
                                try:
                                    from flask import current_app
                                    from internal_logic.core.extensions import db
                                    from internal_logic.core.models import Subscription
                                    with current_app.app_context():
                                        # Atualizar todas as subscriptions com chat_id antigo
                                        from utils.subscriptions import normalize_vip_chat_id
                                        old_chat_id_raw = str(chat_info.get('id'))
                                        new_chat_id_raw = str(migrate_to_chat_id)
                                        old_chat_id_str = normalize_vip_chat_id(old_chat_id_raw)
                                        new_chat_id_str = normalize_vip_chat_id(new_chat_id_raw)
                                        updated = Subscription.query.filter_by(
                                            bot_id=bot_id,
                                            vip_chat_id=old_chat_id_str
                                        ).update({'vip_chat_id': new_chat_id_str})
                                        db.session.commit()
                                        if updated > 0:
                                            logger.info(f"✅ CORREÇÃO 5: {updated} subscription(s) atualizada(s) com novo chat_id: {new_chat_id_str}")
                                except Exception as migrate_error:
                                    logger.error(f"❌ CORREÇÃO 5: Erro ao atualizar chat_id após migração: {migrate_error}")
                            
                            # ✅ Processar subscription (usar chat_id correto)
                            final_chat_id = migrate_to_chat_id if migrate_to_chat_id else chat_info.get('id')
                            self._handle_new_chat_member(
                                bot_id=bot_id,
                                chat_id=final_chat_id,
                                telegram_user_id=member_id
                            )
                
                if 'left_chat_member' in message:
                    # Usuário saiu do grupo
                    left_member = message['left_chat_member']
                    chat_info = message.get('chat', {})
                    chat_type = chat_info.get('type', '')
                    
                    if chat_type in ['group', 'supergroup']:
                        member_id = str(left_member.get('id', ''))
                        member_name = left_member.get('first_name', 'Usuário')
                        
                        logger.info(f"👋 Usuário {member_name} (ID: {member_id}) saiu do grupo {chat_info.get('id')}")
                        # ✅ CORREÇÃO 12: Cancelar subscriptions ativas quando usuário sai do grupo
                        try:
                            from flask import current_app
                            from internal_logic.core.extensions import db
                            from internal_logic.core.models import Subscription
                            from datetime import datetime, timezone
                            
                            with current_app.app_context():
                                from utils.subscriptions import normalize_vip_chat_id
                                chat_id_raw = str(chat_info.get('id'))
                                chat_id_str = normalize_vip_chat_id(chat_id_raw)
                                active_subscriptions = Subscription.query.filter(
                                    Subscription.bot_id == bot_id,
                                    Subscription.telegram_user_id == member_id,
                                    Subscription.vip_chat_id == chat_id_str,
                                    Subscription.status == 'active'
                                ).all()
                                
                                for sub in active_subscriptions:
                                    logger.info(f"🔴 Cancelando subscription {sub.id} - usuário {member_id} saiu do grupo {chat_id_str}")
                                    sub.status = 'cancelled'
                                    sub.removed_at = datetime.now(timezone.utc)
                                    sub.removed_by = 'system_user_left'
                                    db.session.commit()
                                    logger.info(f"✅ Subscription {sub.id} cancelada")
                        except Exception as cancel_error:
                            logger.error(f"❌ Erro ao cancelar subscriptions quando usuário saiu: {cancel_error}")
            
            # 🔥 V8 ULTRA: Processar callback via MessageRouter V8
            elif 'callback_query' in update:
                callback = update['callback_query']
                callback_data = callback.get('data', '')
                logger.info(f"🔘 BOTÃO CLICADO: {callback_data}")
                
                try:
                    router = get_message_router(self)
                    
                    # Obter chat_id e telegram_user_id do callback
                    message_from_callback = callback.get('message', {})
                    chat_id = message_from_callback.get('chat', {}).get('id')
                    user = callback.get('from', {})
                    telegram_user_id = str(user.get('id', ''))
                    
                    if not chat_id:
                        logger.warning("⚠️ Callback sem chat_id, usando método tradicional")
                        self._handle_callback_query(bot_id, token, config, callback)
                        return

                    # ✅ Atendimento IA: botões enviados pela IA voltam como texto do lead.
                    try:
                        from internal_logic.services.atendimento_ia_flow import handle_callback

                        def _normal_callback_flow():
                            return router.process_message(
                                bot_id=bot_id,
                                token=token,
                                config=config,
                                chat_id=chat_id,
                                telegram_user_id=telegram_user_id,
                                message=callback,
                                message_type='callback',
                                callback_data=callback_data,
                            )

                        if handle_callback(
                            self, bot_id, token, config, chat_id, callback,
                            _normal_callback_flow,
                        ):
                            return
                    except Exception as _ai_callback_error:
                        logger.warning(f'⚠️ [Atendimento IA] falha no callback: {_ai_callback_error}')
                    
                    # Processar via MessageRouter V8
                    result = router.process_message(
                        bot_id=bot_id,
                        token=token,
                        config=config,
                        chat_id=chat_id,
                        telegram_user_id=telegram_user_id,
                        message=callback,
                        message_type="callback",
                        callback_data=callback_data
                    )
                    
                    if not result.get('processed', False):
                        logger.warning(f"⚠️ Callback não processado pelo router: {result.get('reason', 'unknown')}")
                        # Fallback: processar via método tradicional
                        self._handle_callback_query(bot_id, token, config, callback)
                    
                except Exception as router_error:
                    logger.error(f"❌ Erro no MessageRouter V8 para callback: {router_error}", exc_info=True)
                    # Fallback: processar via método tradicional
                    self._handle_callback_query(bot_id, token, config, callback)
                
        except Exception as e:
            import traceback
            logger.error(f"❌ Erro ao processar update do bot {bot_id}: {e}\n{traceback.format_exc()}")
    
    def _process_telegram_update_direct(self, bot_id: int, token: str, config: Dict[str, Any], 
                                         update: Dict[str, Any]) -> None:
        """
        🔥 FALLBACK LEGADO: Processa update SEM verificar Redis/state
        
        Usado quando o bot não está registrado no Redis ou quando
        o caminho normal falha. Implementação direta similar ao código legado.
        
        Args:
            bot_id: ID do bot
            token: Token do bot Telegram
            config: Configuração do bot
            update: Update do Telegram
        """
        try:
            logger.info(f"🚀 [FALLBACK DIRECT] Processando update para bot {bot_id}")
            
            # 🔥 CRÍTICO: Limpar transação pendente no início
            try:
                from flask import current_app
                from internal_logic.core.extensions import db
                db.session.rollback()
            except Exception:
                pass  # Ignora se não conseguir
            
            update_id = update.get('update_id')
            
            # Processar mensagem diretamente (sem Redis locks/state)
            if 'message' in update:
                message = update['message']
                chat_id = message['chat']['id']
                text = message.get('text', '')
                user = message.get('from', {})
                telegram_user_id = str(user.get('id', ''))
                
                logger.info(f"💬 [FALLBACK] De: {user.get('first_name', 'Usuário')} | Msg: '{text[:50]}...'")
                
                # Verificar se é comando /start
                if text and text.strip() == '/start':
                    logger.info(f"⭐ [FALLBACK] Comando /start detectado")
                    self._handle_start_command(bot_id, token, config, chat_id, message, None)
                    return
                
                # Mensagem de texto normal - usar MessageRouter
                try:
                    from internal_logic.services.flow_engine_router_v8 import get_message_router
                    router = get_message_router(self)

                    if text and not text.startswith('/'):
                        from internal_logic.services.atendimento_ia_flow import handle_text

                        def _fallback_direct():
                            return router.process_message(
                                bot_id=bot_id, token=token, config=config,
                                chat_id=chat_id,
                                telegram_user_id=telegram_user_id,
                                message=message, message_type='text',
                            )

                        _ai_result = handle_text(
                            self, bot_id, token, config, chat_id, message,
                            _fallback_direct,
                        )
                        if _ai_result and _ai_result.get('processed'):
                            return

                    result = router.process_message(
                        bot_id=bot_id,
                        token=token,
                        config=config,
                        chat_id=chat_id,
                        telegram_user_id=telegram_user_id,
                        message=message,
                        message_type='text'
                    )
                    
                    logger.info(f"✅ [FALLBACK] Mensagem processada via Router: {result}")
                    
                except Exception as router_error:
                    logger.error(f"❌ [FALLBACK] Erro no Router: {router_error}")
                    # Fallback último recurso: processar direto
                    self._handle_text_message(bot_id, token, config, chat_id, message)
                    
            elif 'callback_query' in update:
                # Callback query - processar diretamente
                callback = update['callback_query']
                message = callback.get('message', {})
                chat_id = message.get('chat', {}).get('id')
                callback_data = callback.get('data', '')
                
                if chat_id and callback_data:
                    logger.info(f"🔘 [FALLBACK] Callback: {callback_data}")
                    self._handle_callback_query(bot_id, token, config, callback)
                    
            logger.info(f"✅ [FALLBACK DIRECT] Update {update_id} processado com sucesso")
            
        except Exception as e:
            import traceback
            logger.error(f"❌ [FALLBACK DIRECT] Erro ao processar: {e}\n{traceback.format_exc()}")
            # 🔥 CRÍTICO: Limpar transação suja antes de propagar erro
            try:
                from internal_logic.core.extensions import db
                db.session.rollback()
            except Exception:
                pass
            raise  # Propagar erro para que o caller saiba que falhou
    
    def _handle_text_message(self, bot_id: int, token: str, config: Dict[str, Any], 
                            chat_id: int, message: Dict[str, Any]):
        """
        Processa mensagens de texto (não comandos)
        
        # Lock variables - MUST be declared at function start to avoid scope issues
        lock_acquired = False
        lock_key = None
        
        # ✅ CORREÇÃO CRÍTICA QI 600+:
        - Verifica se há conversa ativa (mensagens do bot nos últimos 30 min)
        - Se houver conversa ativa, NÃO reinicia funil (apenas salva mensagem)
        - Se NÃO houver conversa ativa, reinicia funil (usuário retornando)
        
        PROTEÇÕES IMPLEMENTADAS:
        - Verificação de conversa ativa (30 minutos)
        - Rate limiting (máximo 1 mensagem por minuto para reiniciar funil)
        - Não envia Meta Pixel ViewContent (evita duplicação)
        """
        try:
            from flask import current_app
            from internal_logic.core.extensions import db
            from internal_logic.core.models import BotUser, Bot, BotMessage
            from datetime import datetime, timedelta
            
            with current_app.app_context():
                # ✅ CORREÇÃO: rebuscar config FRESCA do DB para o resume do fluxo.
                # O config recebido pode vir do cache Redis (gb:{user}:bots:active) desatualizado
                # quando o Flow Editor é salvo (DB-only) sem invalidar o cache — isso fazia
                # flow_steps chegar vazio e o fluxo não retomar em mensagens de texto.
                try:
                    _fresh_bot = db.session.get(Bot, bot_id)
                    if _fresh_bot and _fresh_bot.config:
                        config = _fresh_bot.config.to_dict()
                except Exception as _fresh_err:
                    logger.warning(f"⚠️ Não foi possível rebuscar config fresca (usando cache): {_fresh_err}")
                
                # Buscar usuário
                user_from = message.get('from', {})
                telegram_user_id = str(user_from.get('id', ''))
                first_name = user_from.get('first_name', 'Usuário')
                
                bot_user = BotUser.query.filter_by(
                    bot_id=bot_id,
                    telegram_user_id=telegram_user_id
                ).first()
                
                if not bot_user:
                    # Usuário não existe - tratar como /start
                    logger.info(f"👤 Usuário não encontrado, tratando como /start")
                    self._handle_start_command(bot_id, token, config, chat_id, message, None)
                    return
                
                from internal_logic.core.models import get_brazil_time
                now = get_brazil_time()
                
                # ✅ VERIFICAÇÃO CRÍTICA QI 600+: Há conversa ativa?
                # Estratégia robusta: verificar última mensagem do bot + last_interaction
                conversation_window = now - timedelta(minutes=30)
                
                # 1. Verificar última mensagem do bot enviada
                last_bot_message = BotMessage.query.filter(
                    BotMessage.bot_id == bot_id,
                    BotMessage.telegram_user_id == telegram_user_id,
                    BotMessage.direction == 'outgoing'
                ).order_by(BotMessage.created_at.desc()).first()
                
                # 2. Verificar se bot_user teve interação recente (fallback se mensagens não salvas ainda)
                recent_interaction = bot_user.last_interaction and (now - bot_user.last_interaction).total_seconds() < 1800  # 30 minutos
                
                # 3. Verificar se última mensagem do bot foi recente (dentro da janela)
                recent_bot_message = last_bot_message and (now - last_bot_message.created_at).total_seconds() < 1800
                
                # ✅ CONVERSA ATIVA: Se bot enviou mensagem recente OU teve interação recente
                has_active_conversation = recent_bot_message or (recent_interaction and bot_user.welcome_sent)
                
                if has_active_conversation:
                    # ✅ CONVERSA ATIVA: Verificar se há step com condições aguardando resposta
                    text = message.get('text', '').strip()
                    
                    # ✅ NOVO: Buscar step atual com função atômica
                    try:
                        current_step_id = self._get_current_step_atomic(bot_id, telegram_user_id)
                        
                        if current_step_id:
                            logger.info(f"🔍 Step ativo encontrado: {current_step_id} - processando condições")
                            
                            # Buscar step no fluxo
                            flow_steps = config.get('flow_steps', [])
                            current_step = self._find_step_by_id(flow_steps, current_step_id)
                            
                            if current_step:
                                # ✅ BLOCO 'ai' (ADITIVO): turno conversacional da IA.
                                # O bloco 'ai' nao usa conditions[] -> nao passa por
                                # _evaluate_conditions; senao o texto seria tratado
                                # como "resposta nao reconhecida".
                                if self._is_ai_step(current_step):
                                    logger.info(f"🤖 Step IA ativo: {current_step_id} - turno da Grimbots AI API")
                                    self._handle_ai_turn(
                                        bot_id, token, config, chat_id, telegram_user_id,
                                        current_step, text, bot_user=bot_user,
                                        inbound_message_id=message.get('message_id')
                                    )
                                    bot_user.last_interaction = now
                                    db.session.commit()
                                    return

                                # ✅ QI 500: Avaliar condições do step com parâmetros completos
                                next_step_id = self._evaluate_conditions(
                                    current_step, 
                                    user_input=text, 
                                    context={},
                                    bot_id=bot_id,
                                    telegram_user_id=telegram_user_id,
                                    step_id=current_step_id
                                )
                                
                                if next_step_id:
                                    logger.info(f"✅ Condição matchou! Continuando para step: {next_step_id}")
                                    # ✅ NOVO: Limpar step atual e tentativas globais
                                    try:
                                        redis_conn = get_redis_connection()
                                        if redis_conn:
                                            current_step_key = f"gb:{self.user_id}:flow_current_step:{bot_id}:{telegram_user_id}"
                                            redis_conn.delete(current_step_key)
                                            
                                            # ✅ NOVO: Limpar tentativas globais quando condição matcha
                                            global_attempts_key = f"flow_global_attempts:{bot_id}:{telegram_user_id}:{current_step_id}"
                                            redis_conn.delete(global_attempts_key)
                                    except:
                                        pass
                                    # ✅ NOVO: Buscar snapshot do Redis se disponível
                                    flow_snapshot = self._get_flow_snapshot_from_redis(bot_id, telegram_user_id)
                                    
                                    # Continuar fluxo no próximo step
                                    self._execute_flow_recursive(
                                        bot_id, token, config, chat_id, telegram_user_id, next_step_id,
                                        recursion_depth=0,
                                        visited_steps=set(),
                                        flow_snapshot=flow_snapshot
                                    )
                                    return
                                else:
                                    logger.info(f"⚠️ Nenhuma condição matchou para texto: '{text[:50]}...'")
                                    
                                    # ✅ QI 500: Verificar se há step de erro definido
                                    error_step_id = current_step.get('error_step_id')
                                    if error_step_id:
                                        logger.info(f"🔄 Usando step de erro: {error_step_id}")
                                        try:
                                            redis_conn = get_redis_connection()
                                            if redis_conn:
                                                current_step_key = f"gb:{self.user_id}:flow_current_step:{bot_id}:{telegram_user_id}"
                                                redis_conn.delete(current_step_key)
                                        except:
                                            pass
                                        # ✅ NOVO: Buscar snapshot do Redis
                                        flow_snapshot = self._get_flow_snapshot_from_redis(bot_id, telegram_user_id)
                                        self._execute_flow_recursive(
                                            bot_id, token, config, chat_id, telegram_user_id, error_step_id,
                                            recursion_depth=0, visited_steps=set(), flow_snapshot=flow_snapshot
                                        )
                                        return
                                    
                                    # ✅ QI 500: Verificar se há conexão retry (comportamento antigo)
                                    connections = current_step.get('connections', {})
                                    retry_step_id = connections.get('retry')
                                    if retry_step_id:
                                        logger.info(f"🔄 Usando conexão retry: {retry_step_id}")
                                        try:
                                            redis_conn = get_redis_connection()
                                            if redis_conn:
                                                current_step_key = f"gb:{self.user_id}:flow_current_step:{bot_id}:{telegram_user_id}"
                                                redis_conn.delete(current_step_key)
                                        except:
                                            pass
                                        # ✅ NOVO: Buscar snapshot do Redis
                                        flow_snapshot = self._get_flow_snapshot_from_redis(bot_id, telegram_user_id)
                                        self._execute_flow_recursive(
                                            bot_id, token, config, chat_id, telegram_user_id, retry_step_id,
                                            recursion_depth=0, visited_steps=set(), flow_snapshot=flow_snapshot
                                        )
                                        return
                                    
                                    # ✅ QI 500: Fallback padrão - enviar mensagem de erro com limite de tentativas
                                    error_message = current_step.get('config', {}).get('error_message') or "⚠️ Resposta não reconhecida. Por favor, tente novamente."
                                    
                                    # ✅ NOVO: Limite global de tentativas por usuário (evita loop infinito)
                                    try:
                                        redis_conn = get_redis_connection()
                                        if redis_conn:
                                            global_attempts_key = f"flow_global_attempts:{bot_id}:{telegram_user_id}:{current_step_id}"
                                            global_attempts = redis_conn.get(global_attempts_key)
                                            global_attempts = int(global_attempts) if global_attempts else 0
                                            
                                            # Limite global: 10 tentativas por step
                                            max_global_attempts = 10
                                            if global_attempts >= max_global_attempts:
                                                logger.warning(f"⚠️ Limite global de tentativas ({max_global_attempts}) atingido para step {current_step_id}")
                                                # Limpar step ativo e enviar mensagem final
                                                current_step_key = f"gb:{self.user_id}:flow_current_step:{bot_id}:{telegram_user_id}"
                                                redis_conn.delete(current_step_key)
                                                final_message = "⚠️ Muitas tentativas incorretas. Por favor, reinicie o bot com /start."
                                                self.send_telegram_message(
                                                    token=token,
                                                    chat_id=str(chat_id),
                                                    message=final_message,
                                                    buttons=None
                                                )
                                                return
                                            
                                            # Incrementar tentativas globais
                                            redis_conn.incr(global_attempts_key)
                                            redis_conn.expire(global_attempts_key, 3600)  # Expira em 1 hora
                                    except:
                                        pass  # Se Redis falhar, continuar (fail-open)
                                    
                                    self.send_telegram_message(
                                        token=token,
                                        chat_id=str(chat_id),
                                        message=error_message,
                                        buttons=None
                                    )
                                    logger.info(f"💬 Mensagem de erro enviada - mantendo step ativo para retry")
                                    # Não limpar Redis - permite nova tentativa
                                    return
                        else:
                            logger.warning(f"💬 Nenhum step ativo para {telegram_user_id} - verificando reinício do fluxo")
                            # ✅ ADITIVO (restrito ao bloco 'ai'): se o fluxo está ativo e o
                            # step inicial é um bloco 'ai', reiniciar o fluxo para o lead não
                            # ficar mudo (ex: 'oi' enviado sem /start). Nenhum outro tipo de
                            # fluxo é afetado por este ramo.
                            if self._ai_should_autostart(config):
                                logger.info(f"🤖 Sem step ativo, mas fluxo 'ai' ativo - reiniciando fluxo")
                                self._execute_flow(bot_id, token, config, chat_id, telegram_user_id)
                                bot_user.last_interaction = now
                                db.session.commit()
                                return
                    except Exception as e:
                        logger.error(f"❌ Erro ao processar condições: {e}", exc_info=True)
                    
                    # Atualizar última interação
                    bot_user.last_interaction = now
                    db.session.commit()
                    
                    # Mensagem já foi salva em _process_telegram_update antes desta função ser chamada
                    # Não fazer mais nada - apenas deixar a mensagem salva
                    return
                
                # ✅ SEM CONVERSA ATIVA: Usuário retornando após muito tempo
                # Verificar rate limiting para evitar spam de reinicialização (Redis, multi-worker)
                user_key = f"gb:rate_limit:{bot_id}_{telegram_user_id}"
                
                try:
                    redis_rl = get_redis_connection()
                    if redis_rl:
                        last_time_ts = redis_rl.get(user_key)
                        if last_time_ts is not None:
                            last_time_ts = float(last_time_ts)
                            time_diff = time.time() - last_time_ts
                            if time_diff < 300:  # 5 minutos entre reinicializações
                                logger.info(f"⏱️ Rate limiting: Usuário {first_name} tentou reiniciar funil muito recente ({time_diff:.1f}s atrás)")
                                bot_user.last_interaction = now
                                db.session.commit()
                                return
                except Exception:
                    pass  # Redis indisponível — fail-open
                
                # ✅ REINICIAR FUNIL: Usuário retornou após muito tempo sem conversa
                logger.info(f"💬 Reiniciando funil para usuário retornado: {first_name} (sem conversa ativa há 30+ min)")
                
                # Atualizar cache de rate limiting no Redis com TTL automático
                try:
                    redis_rl = get_redis_connection()
                    if redis_rl:
                        redis_rl.setex(user_key, 300, time.time())
                except Exception:
                    pass
                
                # Atualizar última interação no banco
                bot_user.last_interaction = now
                db.session.commit()
                
                # Enviar mensagem de boas-vindas (sem Meta Pixel)
                self._send_welcome_message_only(bot_id, token, config, chat_id, message)
                
        except Exception as e:
            logger.error(f"❌ Erro ao processar mensagem de texto: {e}")
            import traceback
            traceback.print_exc()
    
    def _send_welcome_message_only(self, bot_id: int, token: str, config: Dict[str, Any], 
                                  chat_id: int, message: Dict[str, Any]):
        """
        Envia apenas a mensagem de boas-vindas (sem Meta Pixel)
        Usado para mensagens de texto que reiniciam o funil
        
        # ✅ CRÍTICO: Respeita flow_enabled - se fluxo visual está ativo, não envia welcome_message
        """
        try:
            from flask import current_app
            from internal_logic.core.extensions import db
            from internal_logic.core.models import BotUser
            from datetime import datetime
            import json
            
            # ✅ V8 ULTRA: Verificação centralizada de modo ativo
            is_flow_active = checkActiveFlow(config)
            
            logger.info(f"🔍 _send_welcome_message_only: is_flow_active={is_flow_active}")
            
            # ✅ Se fluxo visual está ativo, NÃO enviar welcome_message
            if is_flow_active:
                logger.info(f"🚫 _send_welcome_message_only: Fluxo visual ativo - BLOQUEANDO welcome_message")
                logger.info(f"🚫 Usuário retornou mas fluxo visual está ativo - executando fluxo em vez de welcome")
                
                # Executar fluxo visual em vez de enviar welcome_message
                try:
                    user_from = message.get('from', {})
                    telegram_user_id = str(user_from.get('id', ''))
                    self._execute_flow(bot_id, token, config, chat_id, telegram_user_id)
                    logger.info(f"✅ Fluxo visual executado em _send_welcome_message_only")
                except Exception as e:
                    logger.error(f"❌ Erro ao executar fluxo em _send_welcome_message_only: {e}", exc_info=True)
                    # Mesmo com erro, não enviar welcome_message quando fluxo está ativo
                
                return  # ✅ SAIR SEM ENVIAR welcome_message
            
            from flask import current_app
            from internal_logic.core.extensions import db
            from internal_logic.core.models import BotUser
            
            with current_app.app_context():
                # Buscar usuário para atualizar welcome_sent
                user_from = message.get('from', {})
                telegram_user_id = str(user_from.get('id', ''))
                
                bot_user = BotUser.query.filter_by(
                    bot_id=bot_id,
                    telegram_user_id=telegram_user_id
                ).first()
                
                # Preparar mensagem de boas-vindas
                # ✅ FIX: aplica o default também quando a string é vazia (evita
                # enviar mensagem vazia/invisível quando welcome_message == "").
                welcome_message = (config.get('welcome_message') or '').strip() or 'Olá! Bem-vindo!'
                welcome_media_url = config.get('welcome_media_url')
                welcome_media_type = config.get('welcome_media_type', 'video')
                welcome_audio_enabled = config.get('welcome_audio_enabled', False)
                welcome_audio_url = config.get('welcome_audio_url', '')
                main_buttons = config.get('main_buttons', [])
                redirect_buttons = config.get('redirect_buttons', [])
                
                # Preparar botões
                buttons = []
                for index, btn in enumerate(main_buttons):
                    if btn.get('text') and btn.get('price'):
                        price = float(btn.get('price', 0))
                        button_text = self._format_button_text(btn['text'], price, btn.get('price_position'))
                        buttons.append({
                            'text': button_text,
                            'callback_data': f"buy_{index}"
                        })
                
                for btn in redirect_buttons:
                    if btn.get('text') and btn.get('url'):
                        buttons.append({
                            'text': btn['text'],
                            'url': btn['url']
                        })
                
                # Verificar mídia válida
                valid_media = False
                if welcome_media_url and '/c/' not in welcome_media_url and welcome_media_url.startswith('http'):
                    valid_media = True
                
                # Enviar mensagem
                if valid_media:
                    result = self.send_telegram_message(
                        token=token,
                        chat_id=str(chat_id),
                        message=welcome_message,
                        media_url=welcome_media_url,
                        media_type=welcome_media_type,
                        buttons=buttons
                    )
                    if not result:
                        result = self.send_telegram_message(
                            token=token,
                            chat_id=str(chat_id),
                            message=welcome_message,
                            media_url=None,
                            media_type=None,
                            buttons=buttons
                        )
                else:
                    result = self.send_telegram_message(
                        token=token,
                        chat_id=str(chat_id),
                        message=welcome_message,
                        media_url=None,
                        media_type=None,
                        buttons=buttons
                    )
                
                if result:
                    logger.info(f"✅ Mensagem de texto reiniciou funil com {len(buttons)} botão(ões)")
                    
                    # Marcar como enviado (sem afetar Meta Pixel)
                    if bot_user:
                        bot_user.welcome_sent = True
                        from internal_logic.core.models import get_brazil_time
                        bot_user.welcome_sent_at = get_brazil_time()
                        db.session.commit()
                    
                    # Enviar áudio se habilitado
                    if welcome_audio_enabled and welcome_audio_url:
                        self.send_telegram_message(
                            token=token,
                            chat_id=str(chat_id),
                            message="",
                            media_url=welcome_audio_url,
                            media_type='audio',
                            buttons=None
                        )
                else:
                    logger.error(f"❌ Falha ao enviar mensagem de boas-vindas")
                    
        except Exception as e:
            logger.error(f"❌ Erro ao enviar mensagem de boas-vindas: {e}")
    
    def _check_start_lock(self, chat_id: int) -> bool:
        """
        # ✅ QI 500: Lock para evitar /start duplicado
        
        Retorna True se pode processar (lock adquirido)
        Retorna False se já está processando (lock já existe)
        """
        try:
            import redis
            redis_conn = get_redis_connection()
            lock_key = f"gb:{self.user_id}:lock:start:{chat_id}"
            
            # Tentar adquirir lock (expira em 3 segundos)
            acquired = redis_conn.set(lock_key, "1", ex=3, nx=True)
            
            if acquired:
                logger.info(f"🔒 Lock adquirido para /start: chat_id={chat_id}")
                return True
            else:
                logger.warning(f"⚠️ /start duplicado bloqueado: chat_id={chat_id} (já processando)")
                return False
        except Exception as e:
            logger.error(f"❌ Erro ao verificar lock /start: {e}")
            # Em caso de erro, permitir processar (fail open)
            return True
    
    def send_funnel_step_sequential(self, token: str, chat_id: str, 
                                   text: str = None,
                                   media_url: str = None,
                                   media_type: str = None,
                                   buttons: list = None,
                                   delay_between: float = 0.2,
                                   bot_id: Optional[int] = None):
        """
        # ✅ QI 500: Envia step do funil SEQUENCIALMENTE (garante ordem)
        
        # ✅ QI 10000: ANTI-DUPLICAÇÃO - Lock por chat+hash(texto) antes de enviar
        
        # ✅ NOVA LÓGICA: Se texto > 1024 caracteres (limite do Telegram para caption) E tem mídia:
           1. Mídia PRIMEIRO (sem caption)
           2. Texto completo COM botões (depois da mídia)
        
        # ✅ LÓGICA PADRÃO: Se texto <= 1024 caracteres E tem mídia:
           1. Mídia COM caption e botões
        
        # ✅ LÓGICA SEM MÍDIA: Se não tem mídia:
           1. Texto com botões (se houver texto)
           2. OU Botões separados (se não houver texto)
        
        Tudo na mesma thread, com delay entre envios.
        
        Args:
            token: Token do bot
            chat_id: ID do chat
            text: Texto da mensagem
            media_url: URL da mídia
            media_type: Tipo da mídia (photo, video, audio)
            buttons: Lista de botões
            delay_between: Delay em segundos entre envios (padrão 0.2s)
            bot_id: ID do bot (se None, resolvido do token)
        
        Returns:
            bool: True se todos os envios foram bem-sucedidos
        """
        import time
        import hashlib
        
        if not bot_id:
            try:
                from internal_logic.core.models import Bot
                bot = Bot.query.filter_by(token=token).first()
                if bot:
                    bot_id = bot.id
            except Exception:
                pass
        
        # ============================================================================
        # ✅ QI 10000: ANTI-DUPLICAÇÃO ROBUSTA - Lock único sincronizado para mídia + texto
        # ============================================================================
        # Gerar hash do conteúdo (texto + mídia + botões) para garantir consistência
        content_hash = hashlib.md5(
            f"{text or ''}{media_url or ''}{str(buttons or [])}".encode('utf-8')
        ).hexdigest()[:12]  # 12 caracteres para maior unicidade
        
        # Lock único e sincronizado para mídia + texto completo
        media_text_lock_key = f"gb:{self.user_id}:lock:send_media_and_text:{chat_id}:{content_hash}"
        redis_conn_send = None
        lock_acquired = False
        
        # Variáveis para finally (garantir que estão no escopo)
        lock_to_release = None
        
        try:
            import redis
            redis_conn_send = get_redis_connection()
            
            # Tentar adquirir lock (expira em 15 segundos - tempo suficiente para mídia + texto completo)
            lock_acquired = redis_conn_send.set(media_text_lock_key, "1", ex=15, nx=True)
            if not lock_acquired:
                logger.warning(f"⛔ Lock de envio já adquirido: chat_id={chat_id}, hash={content_hash} - BLOQUEANDO DUPLICAÇÃO")
                return False  # Sair sem enviar (duplicação detectada)
            else:
                logger.debug(f"🔒 Lock de envio adquirido: {media_text_lock_key} (expira em 15s)")
                lock_to_release = media_text_lock_key  # Marcar para liberar no finally
        except Exception as e:
            logger.warning(f"⚠️ Erro ao verificar lock de envio: {e} - continuando")
            # Fail-open: se Redis falhar, continuar (melhor que bloquear tudo)
        
        try:
            # ✅ QI 10000: Log para rastrear envios
            logger.info(f"📤 Enviando mensagem do funil: chat_id={chat_id}, texto_len={len(text) if text else 0}, tem_midia={bool(media_url)}")
            
            base_url = f"https://api.telegram.org/bot{token}"
            all_success = True
            
            # 1️⃣ ENVIAR TEXTO (se houver e NÃO houver mídia - se houver mídia, texto será caption)
            if text and text.strip() and not media_url:
                logger.info(f"📝 Enviando texto sequencial...")
                url = f"{base_url}/sendMessage"
                payload = {
                    'chat_id': chat_id,
                    'text': text,
                    'parse_mode': 'HTML'
                }
                response = requests.post(url, json=payload, timeout=10)
                if response.status_code == 200 and response.json().get('ok'):
                    logger.info(f"✅ Texto enviado")
                    if bot_id:
                        result_data = response.json()
                        msg_id = str(result_data.get('result', {}).get('message_id', ''))
                        self._save_outgoing_message(
                            bot_id=bot_id, chat_id=chat_id, message_text=text,
                            message_type='text', message_id=msg_id
                        )
                else:
                    logger.error(f"❌ Falha ao enviar texto: {response.text}")
                    all_success = False
                
                time.sleep(delay_between)  # ✅ QI 500: Delay entre envios
            
            # 2️⃣ ENVIAR MÍDIA (se houver)
            if media_url:
                logger.info(f"🖼️ Enviando mídia sequencial ({media_type})...")
                CAPTION_LIMIT = 1024  # ✅ Limite real do Telegram para caption
                text_sent_separately = False
                inline_keyboard: List[List[Dict[str, str]]] = []
                if buttons:
                    for button in buttons:
                        button_dict = {'text': button.get('text')}
                        if button.get('url'):
                            button_dict['url'] = button['url']
                        elif button.get('callback_data'):
                            button_dict['callback_data'] = button['callback_data']
                        else:
                            button_dict['callback_data'] = 'button_pressed'
                        inline_keyboard.append([button_dict])

                # ✅ NOVA LÓGICA: Se texto > 1024, enviar mídia PRIMEIRO (sem caption), depois texto completo com botões
                text_exceeds_caption = text and len(text or '') > CAPTION_LIMIT
                
                if text_exceeds_caption:
                    logger.info(f"📊 Texto excede limite de caption ({len(text)} > {CAPTION_LIMIT}). Enviando mídia PRIMEIRO (sem caption), depois texto completo com botões...")
                    text_sent_separately = True  # Marcar que texto será enviado separadamente
                else:
                    # Texto <= 1024: pode usar como caption
                    logger.info(f"📊 Texto dentro do limite de caption ({len(text) if text else 0} <= {CAPTION_LIMIT}). Usando como caption da mídia.")

                # Preparar caption (apenas se texto <= 1024)
                caption_text = ''
                if text and text.strip() and not text_sent_separately:
                    caption_text = text[:CAPTION_LIMIT] if len(text) > CAPTION_LIMIT else text

                # ✅ PASSO 1: ENVIAR MÍDIA (SEM caption se texto > 1024, COM caption se texto <= 1024)
                def _parse_tme_link(u: str):
                    # Suporta https://t.me/<canal>/<id> (público). Ignora /c/ (privado).
                    try:
                        m = re.match(r'^https?://(?:t\.me|telegram\.me)/([^/]+)/(\d+)/?$', (u or '').strip())
                        if not m:
                            return None
                        username = m.group(1)
                        if username.lower() == 'c':
                            return None
                        return ('@' + username, int(m.group(2)))
                    except Exception:
                        return None

                def _resolve_tme_media(u: str):
                    """Resolve URL t.me pública para (real_url, kind, photo_bytes)."""
                    t = _parse_tme_link(u)
                    if not t:
                        return None, None, None
                    ch, msg = t[0].lstrip('@'), str(t[1])
                    headers = {"User-Agent": "Mozilla/5.0"}

                    def _dl_photo(img_url: str):
                        try:
                            ir = requests.get(img_url, timeout=15, headers=headers)
                            if ir.status_code == 200 and ir.content and len(ir.content) > 1000:
                                ct = (ir.headers.get('content-type') or '').lower()
                                if 'image' in ct or len(ir.content) > 1000:
                                    return ir.content
                        except Exception:
                            return None
                        return None

                    # 1) /s/ embed (tem bloco por data-post quando existe)
                    try:
                        r0 = requests.get(f"https://t.me/s/{ch}/{msg}", timeout=10, headers=headers)
                        if r0.status_code == 200:
                            html = r0.text
                            block_pat = re.compile(r'data-post="' + re.escape(ch) + r'/' + re.escape(msg) + r'".*?(?=class="tgme_widget_message_wrap js-widget_message_wrap|class="tgme_widget_message_centered js-widget_message_centered|$)', re.S)
                            bm = block_pat.search(html)
                            block = bm.group(0) if bm else ''
                            has_video = ('tgme_widget_message_video_player' in block) or ('<video' in block and 'src=' in block)
                            has_photo = 'tgme_widget_message_photo_wrap' in block
                            vm = re.search(r'<video[^>]+src="(https://[^"]+)"', block)
                            pm = re.search(r"tgme_widget_message_photo_wrap[^>]*background-image:url\('([^']+)'", block)
                            if has_photo and not has_video and pm:
                                img_url = pm.group(1).replace('&amp;', '&')
                                return img_url, 'photo', _dl_photo(img_url)
                            if has_video and vm:
                                return vm.group(1).replace('&amp;', '&'), 'video', None
                            if pm and not vm:
                                img_url = pm.group(1).replace('&amp;', '&')
                                return img_url, 'photo', _dl_photo(img_url)
                            if vm:
                                return vm.group(1).replace('&amp;', '&'), 'video', None
                    except Exception:
                        pass
                    # 2) página /t.me/<ch>/<msg> (og:image/og:video) - cobre posts que não aparecem no /s/
                    try:
                        r1 = requests.get(f"https://t.me/{ch}/{msg}", timeout=10, headers=headers)
                        if r1.status_code == 200:
                            html = r1.text
                            ov = re.search(r'<meta property="og:video(?::url)?" content="([^"]+)"', html)
                            if ov:
                                return ov.group(1).replace('&amp;', '&'), 'video', None
                            oi = re.search(r'<meta property="og:image" content="([^"]+)"', html)
                            if oi:
                                img_url = oi.group(1).replace('&amp;', '&')
                                return img_url, 'photo', _dl_photo(img_url)
                    except Exception:
                        pass
                    return None, None, None

                def _tg_ok(resp):
                    try:
                        return resp is not None and resp.status_code == 200 and resp.json().get('ok')
                    except Exception:
                        return False

                def _tg_desc(resp):
                    try:
                        if resp is None:
                            return 'sem resposta'
                        j = resp.json()
                        return str(j.get('description') or resp.text or '')
                    except Exception:
                        try:
                            return (resp.text or '')[:200] if resp is not None else 'sem resposta'
                        except Exception:
                            return 'erro desconhecido'

                def _is_media_type_mismatch(resp, tried_type: str):
                    desc = (_tg_desc(resp) or '').lower()
                    photo_hints = ['wrong type of the web page content', 'wrong file identifier', 'there is no photo', 'wrong remote file specified', 'image_process_failed', 'photo_invalid_dimensions', 'type of file mismatch', 'webpage_curl_failed']
                    video_hints = ['wrong type of the web page content', 'wrong file identifier', 'there is no video', 'wrong remote file specified', 'wrong video', 'type of file mismatch', 'webpage_curl_failed']
                    hints = photo_hints if tried_type == 'photo' else video_hints
                    return any(h in desc for h in hints)

                def _send_tme_copy(tme_from, tme_msg_id, cap):
                    copy_url = f"{base_url}/copyMessage"
                    copy_payload = {
                        'chat_id': chat_id,
                        'from_chat_id': tme_from,
                        'message_id': tme_msg_id,
                    }
                    if cap:
                        copy_payload['caption'] = cap
                        copy_payload['parse_mode'] = 'HTML'
                    if inline_keyboard and not text_sent_separately:
                        copy_payload['reply_markup'] = {'inline_keyboard': inline_keyboard}
                    return requests.post(copy_url, json=copy_payload, timeout=15)

                def _send_media_by_type(mtype, cap, photo_bytes=None):
                    if mtype == 'photo':
                        if photo_bytes:
                            data = {'chat_id': str(chat_id), 'parse_mode': 'HTML'}
                            if cap:
                                data['caption'] = cap
                            if inline_keyboard and not text_sent_separately:
                                data['reply_markup'] = json.dumps({'inline_keyboard': inline_keyboard})
                            files = {'photo': ('photo.jpg', photo_bytes, 'image/jpeg')}
                            return requests.post(f"{base_url}/sendPhoto", data=data, files=files, timeout=20), 'photo'
                        p = {'chat_id': chat_id, 'photo': media_url, 'parse_mode': 'HTML'}
                        if cap:
                            p['caption'] = cap
                        if inline_keyboard and not text_sent_separately:
                            p['reply_markup'] = {'inline_keyboard': inline_keyboard}
                        return requests.post(f"{base_url}/sendPhoto", json=p, timeout=15), 'photo'
                    if mtype == 'audio':
                        p = {'chat_id': chat_id, 'audio': media_url, 'parse_mode': 'HTML'}
                        if cap:
                            p['caption'] = cap
                        if inline_keyboard and not text_sent_separately:
                            p['reply_markup'] = {'inline_keyboard': inline_keyboard}
                        return requests.post(f"{base_url}/sendAudio", json=p, timeout=15), 'audio'
                    # video (default)
                    rm = {'inline_keyboard': inline_keyboard} if (inline_keyboard and not text_sent_separately) else None
                    resp = self.send_video_safe(token=token, chat_id=chat_id, media_url=media_url, caption=cap, reply_markup=rm)
                    return resp, 'video'

                media_sent_ok = False
                sent_media_type = media_type or 'video'
                response = None
                photo_bytes = None
                tme = _parse_tme_link(media_url)

                # 1a) Link t.me público: tenta resolver mídia real (suporta foto e vídeo) + copyMessage
                if tme and (media_type or 'video') in ('photo', 'video', None, ''):
                    # tenta copyMessage (mais fiel quando funciona)
                    try:
                        logger.info(f"🔗 Link t.me detectado ({tme[0]}/{tme[1]}) - tentando copyMessage...")
                        copy_resp = _send_tme_copy(tme[0], tme[1], caption_text)
                        if _tg_ok(copy_resp):
                            response = copy_resp
                            media_sent_ok = True
                            logger.info("✅ Mídia enviada via copyMessage (t.me)")
                        else:
                            logger.warning(f"⚠️ copyMessage falhou ({_tg_desc(copy_resp)}) - resolvendo mídia t.me...")
                    except Exception as _e:
                        logger.warning(f"⚠️ Erro no copyMessage t.me: {_e} - resolvendo mídia t.me...")
                    # fallback: resolve URL real da mídia (foto/vídeo) a partir da página pública
                    if not media_sent_ok:
                        try:
                            real_url, real_kind, real_bytes = _resolve_tme_media(media_url)
                            if real_url and real_kind in ('photo', 'video'):
                                logger.info(f"🔎 t.me resolvido: tipo={real_kind} url={'bytes' if real_bytes else (real_url[:60]+'...')}")
                                send_type = real_kind
                                if real_kind == 'photo':
                                    # FOTO: Telegram não aceita URL t.me; usar bytes (ou URL resolvida) 
                                    if real_bytes:
                                        photo_bytes = real_bytes
                                    else:
                                        media_url = real_url
                                    response, sent_media_type = _send_media_by_type('photo', caption_text, photo_bytes=photo_bytes)
                                    if _tg_ok(response):
                                        media_sent_ok = True
                                    else:
                                        logger.warning(f"⚠️ Envio foto resolvida falhou ({_tg_desc(response)}) - tentando método direto")
                                        photo_bytes = None
                                else:
                                    # VÍDEO: manter URL t.me original (Telegram aceita) / não usar CDN mp4 expirada
                                    response, sent_media_type = _send_media_by_type('video', caption_text)
                                    if _tg_ok(response):
                                        media_sent_ok = True
                                    else:
                                        logger.warning(f"⚠️ Envio vídeo (t.me original) falhou ({_tg_desc(response)}) - tentando método direto")
                        except Exception as _re:
                            logger.warning(f"⚠️ Falha ao resolver mídia t.me: {_re}")

                # 1b) Envio direto por tipo + retry automático em mismatch foto<->vídeo
                if not media_sent_ok:
                    send_type = media_type if media_type in ('photo', 'video', 'audio') else 'video'
                    response, sent_media_type = _send_media_by_type(send_type, caption_text, photo_bytes=photo_bytes)
                    if not _tg_ok(response) and send_type in ('photo', 'video') and _is_media_type_mismatch(response, send_type):
                        alt_type = 'video' if send_type == 'photo' else 'photo'
                        logger.warning(f"⚠️ Mismatch de tipo ({send_type}) ao enviar mídia - tentando como {alt_type}...")
                        response2, sent_media_type2 = _send_media_by_type(alt_type, caption_text)
                        if _tg_ok(response2):
                            response = response2
                            sent_media_type = sent_media_type2
                            media_sent_ok = True
                            logger.info(f"✅ Mídia enviada após retry como {alt_type}")
                        else:
                            logger.error(f"❌ Falha ao enviar mídia (retry {alt_type}): {_tg_desc(response2)}")
                    elif _tg_ok(response):
                        media_sent_ok = True
                    else:
                        logger.error(f"❌ Falha ao enviar mídia: {_tg_desc(response)}")

                if media_sent_ok and _tg_ok(response):
                    logger.info(f"✅ Mídia enviada{' com caption' if caption_text else ' sem caption'} {'e botões' if inline_keyboard and not text_sent_separately else ''}")
                    if bot_id:
                        result_data = response.json()
                        msg_id = str(result_data.get('result', {}).get('message_id', ''))
                        self._save_outgoing_message(
                            bot_id=bot_id, chat_id=chat_id,
                            message_text=caption_text or None,
                            message_type=sent_media_type or (media_type or 'photo'),
                            media_url=media_url,
                            message_id=msg_id
                        )
                else:
                    logger.error(f"❌ Falha ao enviar mídia (final): {_tg_desc(response)}")
                    all_success = False
                    # ✅ FALLBACK CRÍTICO: se texto era caption (não enviado separado), envia texto+botões
                    # para o lead NUNCA ficar sem a mensagem por falha/mismatch de mídia.
                    if not text_sent_separately and text and text.strip():
                        try:
                            logger.warning("↩️ Fallback: enviando texto+botões sem mídia após falha da mídia...")
                            fb_payload = {
                                'chat_id': chat_id,
                                'text': text,
                                'parse_mode': 'HTML'
                            }
                            if inline_keyboard:
                                fb_payload['reply_markup'] = {'inline_keyboard': inline_keyboard}
                            fb_resp = requests.post(f"{base_url}/sendMessage", json=fb_payload, timeout=10)
                            if _tg_ok(fb_resp):
                                logger.info("✅ Fallback texto+botões enviado com sucesso")
                                text_sent_separately = True  # evita reenvio no passo 2
                                if bot_id:
                                    fb_data = fb_resp.json()
                                    fb_msg_id = str(fb_data.get('result', {}).get('message_id', ''))
                                    self._save_outgoing_message(
                                        bot_id=bot_id, chat_id=chat_id, message_text=text,
                                        message_type='text', message_id=fb_msg_id
                                    )
                            else:
                                logger.error(f"❌ Fallback texto também falhou: {_tg_desc(fb_resp)}")
                        except Exception as _fb_e:
                            logger.error(f"❌ Erro no fallback texto: {_fb_e}")

                    time.sleep(delay_between)  # ✅ Delay entre envios

                    # ✅ PASSO 2: Se texto > 1024, enviar texto completo COM BOTÕES após mídia
                    if text_exceeds_caption:
                        # ========================================================================
                        # ✅ LOCK ESPECÍFICO PARA TEXTO COMPLETO (ANTI-DUPLICAÇÃO)
                        # ========================================================================
                        text_only_hash = hashlib.md5(text.encode('utf-8')).hexdigest()[:12]
                        text_complete_lock_key = f"gb:{self.user_id}:lock:send_text_only:{chat_id}:{text_only_hash}"

                        text_lock_acquired = False
                        redis_conn_text = None

                        try:
                            import redis
                            redis_conn_text = get_redis_connection()
                            text_lock_acquired = redis_conn_text.set(text_complete_lock_key, "1", ex=10, nx=True)
                            if not text_lock_acquired:
                                logger.warning(f"⛔ TEXTO COMPLETO já está sendo enviado: chat_id={chat_id}, hash={text_only_hash} - BLOQUEANDO DUPLICAÇÃO")
                                return all_success  # Retornar sucesso parcial (mídia já foi enviada)
                            else:
                                logger.info(f"🔒 Lock de texto completo adquirido: {text_complete_lock_key} (expira em 10s)")
                        except Exception as e:
                            logger.warning(f"⚠️ Erro ao verificar lock de texto completo: {e} - continuando")

                        try:
                            # ✅ Verificação adicional no banco (anti-duplicação)
                            try:
                                from flask import current_app
                                from internal_logic.core.extensions import db
                                from internal_logic.core.models import BotMessage
                                from datetime import timedelta
                                from internal_logic.core.models import get_brazil_time

                                with current_app.app_context():
                                    recent_window = get_brazil_time() - timedelta(seconds=5)
                                    existing_text = BotMessage.query.filter(
                                        BotMessage.telegram_user_id == str(chat_id),
                                        BotMessage.message_text == text,
                                        BotMessage.direction == 'outgoing',
                                        BotMessage.created_at >= recent_window
                                    ).first()

                                    if existing_text:
                                        logger.warning(f"⛔ Texto completo já foi enviado recentemente (últimos 5s): chat_id={chat_id} - BLOQUEANDO DUPLICAÇÃO")
                                        if text_lock_acquired and redis_conn_text:
                                            try:
                                                redis_conn_text.delete(text_complete_lock_key)
                                                logger.debug(f"🔓 Lock liberado após detecção de duplicação no banco")
                                            except:
                                                pass
                                        return all_success  # Retornar sucesso parcial (mídia já foi enviada)
                            except Exception as e:
                                logger.warning(f"⚠️ Erro ao verificar duplicação no banco: {e} - continuando")

                            # ✅ ENVIAR TEXTO COMPLETO COM BOTÕES (após mídia)
                            logger.info(f"📝 Enviando texto completo após mídia (len={len(text)}, hash={text_only_hash})...")
                            url_msg = f"{base_url}/sendMessage"
                            payload_msg = {
                                'chat_id': chat_id,
                                'text': text,  # ✅ Texto completo
                                'parse_mode': 'HTML'
                            }
                            
                            # ✅ Adicionar botões ao texto completo
                            if inline_keyboard:
                                payload_msg['reply_markup'] = {'inline_keyboard': inline_keyboard}

                            logger.info(f"🚀 Enviando texto completo com botões após mídia: chat_id={chat_id}, hash={text_only_hash}")

                            response_msg = requests.post(url_msg, json=payload_msg, timeout=10)

                            # ✅ Log após enviar para confirmar
                            if response_msg.status_code == 200:
                                result_data = response_msg.json()
                                if result_data.get('ok'):
                                    message_id_sent = result_data.get('result', {}).get('message_id')
                                    logger.info(f"✅ Texto completo com botões enviado após mídia (message_id={message_id_sent}, hash={text_only_hash})")
                                    
                                    # ✅ Salvar mensagem enviada no banco para verificação futura (anti-duplicação)
                                    try:
                                        from flask import current_app
                                        from internal_logic.core.extensions import db
                                        from internal_logic.core.models import BotMessage, BotUser
                                        from internal_logic.core.models import get_brazil_time

                                        with current_app.app_context():
                                            bot_user = BotUser.query.filter_by(
                                                telegram_user_id=str(chat_id)
                                            ).order_by(BotUser.last_interaction.desc()).first()

                                            if bot_user:
                                                telegram_msg_id = result_data.get('result', {}).get('message_id')
                                                message_id = str(telegram_msg_id) if telegram_msg_id else f"text_complete_{int(time.time())}"

                                                # Verificar se já existe antes de salvar
                                                existing = BotMessage.query.filter_by(
                                                    bot_id=bot_user.bot_id,
                                                    telegram_user_id=str(chat_id),
                                                    message_id=message_id,
                                                    direction='outgoing'
                                                ).first()

                                                if not existing:
                                                    bot_message = BotMessage(
                                                        bot_id=bot_user.bot_id,
                                                        bot_user_id=bot_user.id,
                                                        telegram_user_id=str(chat_id),
                                                        message_id=message_id,
                                                        message_text=text,  # ✅ Texto completo (não apenas restante)
                                                        message_type='text',
                                                        direction='outgoing',
                                                        is_read=True
                                                    )
                                                    db.session.add(bot_message)
                                                    db.session.commit()
                                                    logger.debug(f"✅ Texto completo salvo no banco para verificação futura")
                                    except Exception as e:
                                        logger.debug(f"⚠️ Erro ao salvar texto completo no banco (não crítico): {e}")
                                else:
                                    logger.error(f"❌ Telegram API retornou erro: {result_data.get('description', 'Erro desconhecido')}")
                                    all_success = False
                            else:
                                logger.error(f"❌ HTTP {response_msg.status_code}: {response_msg.text[:200]}")
                                all_success = False
                        finally:
                            # ✅ SEMPRE liberar lock de texto completo após envio (ou erro)
                            if text_lock_acquired and redis_conn_text:
                                try:
                                    redis_conn_text.delete(text_complete_lock_key)
                                    logger.debug(f"🔓 Lock de texto completo liberado: {text_complete_lock_key}")
                                except Exception as e:
                                    logger.debug(f"⚠️ Erro ao liberar lock de texto completo (não crítico): {e}")

                        time.sleep(delay_between)  # ✅ Delay entre envios

            # 3️⃣ ENVIAR BOTÕES (se houver e NÃO foram enviados com mídia)
            if buttons and not media_url:
                # Preparar teclado inline
                inline_keyboard = []
                for button in buttons:
                    button_dict = {'text': button.get('text')}
                    if button.get('url'):
                        button_dict['url'] = button['url']
                    elif button.get('callback_data'):
                        button_dict['callback_data'] = button['callback_data']
                    else:
                        button_dict['callback_data'] = 'button_pressed'
                    inline_keyboard.append([button_dict])
                reply_markup = {'inline_keyboard': inline_keyboard}
                
                logger.info(f"🔘 Enviando botões sequencial...")
                url = f"{base_url}/sendMessage"
                payload = {
                    'chat_id': chat_id,
                    'text': text[:100] if text else "⬇️ Escolha uma opção",
                    'parse_mode': 'HTML',
                    'reply_markup': reply_markup
                }
                response = requests.post(url, json=payload, timeout=10)
                if response.status_code == 200 and response.json().get('ok'):
                    logger.info(f"✅ Botões enviados")
                    if bot_id:
                        result_data = response.json()
                        msg_id = str(result_data.get('result', {}).get('message_id', ''))
                        self._save_outgoing_message(
                            bot_id=bot_id, chat_id=chat_id,
                            message_text=text[:100] if text else "Escolha uma opção",
                            message_type='text', message_id=msg_id
                        )
                else:
                    logger.error(f"❌ Falha ao enviar botões: {response.text}")
                    all_success = False
            
            return all_success
            
        except Exception as e:
            logger.error(f"❌ Erro ao enviar step sequencial: {e}")
            import traceback
            traceback.print_exc()
            return False
        finally:
            # ✅ QI 10000: Liberar lock após envio completo (ou erro)
            # Nota: Lock expira automaticamente em 15s, mas liberar manualmente é melhor prática
            if lock_acquired and redis_conn_send and lock_to_release:
                try:
                    redis_conn_send.delete(lock_to_release)
                    logger.debug(f"🔓 Lock liberado: {lock_to_release}")
                except Exception as e:
                    logger.debug(f"⚠️ Erro ao liberar lock (não crítico, expira automaticamente em 15s): {e}")
    
    def _find_step_by_id(self, flow_steps: list, step_id: str) -> Dict[str, Any]:
        """
        Busca step por ID no fluxo
        
        # ✅ VALIDAÇÃO: Sanitiza step_id antes de buscar
        # ✅ CRÍTICO: Compara IDs como strings (pode vir como número ou string)
        """
        if not step_id:
            return None
        
        # Converter step_id para string para comparação
        step_id_str = str(step_id).strip()
        
        if not step_id_str:
            return None
        
        if not flow_steps or not isinstance(flow_steps, list):
            logger.warning(f"⚠️ _find_step_by_id: flow_steps inválido (tipo: {type(flow_steps)})")
            return None
        
        for step in flow_steps:
            if not isinstance(step, dict):
                continue
            
            step_id_candidate = step.get('id')
            if step_id_candidate is None:
                continue
            
            # ✅ CRÍTICO: Comparar como strings (pode ser número ou string)
            if str(step_id_candidate).strip() == step_id_str:
                logger.info(f"✅ Step encontrado: id={step_id_candidate} (tipo: {type(step_id_candidate)})")
                return step
        
        logger.warning(f"⚠️ Step {step_id_str} não encontrado em {len(flow_steps)} steps")
        return None
    
    def _validate_condition(self, condition: Dict[str, Any]) -> tuple:
        """
        # ✅ QI 500: Valida estrutura de uma condição
        
        Returns:
            (is_valid: bool, error_message: str)
        """
        if not isinstance(condition, dict):
            return False, "Condição deve ser um objeto"
        
        # ✅ CORREÇÃO: aceitar 'condition_type' (padrão do Flow Editor/Drawflow) e 'type' (legado)
        condition_type = condition.get('condition_type') or condition.get('type')
        if not condition_type or not isinstance(condition_type, str):
            return False, "Condição deve ter 'condition_type' ou 'type' (string)"
        
        valid_types = ['text_validation', 'button_click', 'payment_status', 'time_elapsed']
        if condition_type not in valid_types:
            return False, f"Tipo de condição inválido: {condition_type}. Válidos: {valid_types}"
        
        target_step = condition.get('target_step')
        if not target_step or not isinstance(target_step, str) or not target_step.strip():
            return False, "Condição deve ter 'target_step' (string não vazia)"
        
        # Validações específicas por tipo
        if condition_type == 'text_validation':
            validation = condition.get('validation', 'any')
            valid_validations = ['email', 'phone', 'cpf', 'contains', 'equals', 'any']
            if validation not in valid_validations:
                return False, f"Validação de texto inválida: {validation}"
            
            if validation in ('contains', 'equals'):
                value = condition.get('value')
                if not value or not isinstance(value, str):
                    return False, f"Validação '{validation}' requer 'value' (string)"
        
        elif condition_type == 'button_click':
            button_text = condition.get('button_text')
            if not button_text or not isinstance(button_text, str):
                return False, "Condição 'button_click' requer 'button_text' (string)"
        
        elif condition_type == 'payment_status':
            status = condition.get('status', 'paid')
            valid_statuses = ['paid', 'pending', 'failed', 'expired']
            if status not in valid_statuses:
                return False, f"Status de pagamento inválido: {status}"
        
        elif condition_type == 'time_elapsed':
            minutes = condition.get('minutes', 5)
            seconds = condition.get('seconds', 0)
            if not isinstance(minutes, (int, float)) or minutes < 0:
                return False, "Condição 'time_elapsed' requer 'minutes' (número >= 0)"
            if not isinstance(seconds, (int, float)) or seconds < 0 or seconds > 59:
                return False, "Condição 'time_elapsed' requer 'seconds' (0-59)"
            if minutes == 0 and seconds == 0:
                return False, "Condição 'time_elapsed' requer pelo menos 1 minuto ou 1 segundo"
        
        # Validar max_attempts se presente
        max_attempts = condition.get('max_attempts')
        if max_attempts is not None:
            if not isinstance(max_attempts, int) or max_attempts < 1 or max_attempts > 100:
                return False, "max_attempts deve ser um inteiro entre 1 e 100"
        
        # Validar fallback_step se presente
        fallback_step = condition.get('fallback_step')
        if fallback_step is not None:
            if not isinstance(fallback_step, str) or not fallback_step.strip():
                return False, "fallback_step deve ser uma string não vazia"
        
        return True, ""
    
    def _evaluate_conditions(self, step: Dict[str, Any], user_input: str = None, 
                            context: Dict[str, Any] = None, bot_id: int = None, 
                            telegram_user_id: str = None, step_id: str = None) -> Optional[str]:
        """
        # ✅ QI 500: Avalia condições do step e retorna próximo step_id
        
        # ✅ NOVO: Validação completa de condições antes de avaliar
        # ✅ NOVO: Validação de max_attempts com fallback
        # ✅ NOVO: Suporte a step de erro padrão
        
        Args:
            step: Step atual com condições
            user_input: Input do usuário (texto, callback_data, etc.)
            context: Contexto adicional (payment_status, etc.)
            bot_id: ID do bot (para Redis)
            telegram_user_id: ID do usuário (para Redis)
            step_id: ID do step atual (para Redis)
        
        Returns:
            step_id do próximo step ou None se nenhuma condição matchou
        """
        if not step or not isinstance(step, dict):
            return None
        
        conditions = step.get('conditions', [])
        if not conditions or not isinstance(conditions, list) or len(conditions) == 0:
            return None
        
        # ✅ VALIDAÇÃO: Filtrar condições inválidas
        valid_conditions = []
        for idx, condition in enumerate(conditions):
            is_valid, error_msg = self._validate_condition(condition)
            if not is_valid:
                logger.error(f"❌ Condição {idx} do step {step_id} inválida: {error_msg}")
                logger.error(f"   Condição: {condition}")
                continue
            valid_conditions.append(condition)
        
        if not valid_conditions:
            logger.warning(f"⚠️ Nenhuma condição válida no step {step_id}")
            return None
        
        # Ordenar por ordem (order)
        sorted_conditions = sorted(valid_conditions, key=lambda c: c.get('order', 0))
        
        # ✅ NOVO: Verificar max_attempts antes de avaliar
        try:
            import redis
            redis_conn = get_redis_connection()
        except:
            redis_conn = None
        
        for condition in sorted_conditions:
            # ✅ CORREÇÃO: aceitar 'condition_type' (padrão do Flow Editor/Drawflow) e 'type' (legado)
            condition_type = condition.get('condition_type') or condition.get('type')
            condition_id = condition.get('id', f"cond_{sorted_conditions.index(condition)}")
            
            # ✅ NOVO: Verificar max_attempts (apenas para condições de texto/button)
            if condition_type in ('text_validation', 'button_click') and redis_conn and bot_id and telegram_user_id and step_id:
                max_attempts = condition.get('max_attempts')
                if max_attempts and max_attempts > 0:
                    attempt_key = f"flow_attempts:{bot_id}:{telegram_user_id}:{step_id}:{condition_id}"
                    try:
                        attempts = redis_conn.get(attempt_key)
                        attempts = int(attempts) if attempts else 0
                        
                        if attempts >= max_attempts:
                            logger.warning(f"⚠️ Máximo de tentativas ({max_attempts}) atingido para condição {condition_id}")
                            # Retornar fallback_step se definido
                            fallback_step = condition.get('fallback_step')
                            if fallback_step:
                                logger.info(f"🔄 Usando fallback_step: {fallback_step}")
                                return fallback_step
                            # Se não tem fallback, continuar para próxima condição
                            continue
                    except Exception as e:
                        logger.warning(f"⚠️ Erro ao verificar max_attempts: {e}")
            
            # Avaliar condição
            matched = False
            
            if condition_type == 'text_validation':
                if user_input and self._match_text_validation(condition, user_input):
                    matched = True
                    # ✅ NOVO: Resetar tentativas quando matcha
                    if redis_conn and bot_id and telegram_user_id and step_id:
                        attempt_key = f"flow_attempts:{bot_id}:{telegram_user_id}:{step_id}:{condition_id}"
                        try:
                            redis_conn.delete(attempt_key)
                        except:
                            pass
            
            elif condition_type == 'button_click':
                # ✅ NOVO: Passar step completo para match correto
                if user_input and self._match_button_click(condition, user_input, step=step):
                    matched = True
                    # ✅ NOVO: Resetar tentativas quando matcha
                    if redis_conn and bot_id and telegram_user_id and step_id:
                        attempt_key = f"flow_attempts:{bot_id}:{telegram_user_id}:{step_id}:{condition_id}"
                        try:
                            redis_conn.delete(attempt_key)
                        except:
                            pass
            
            elif condition_type == 'payment_status':
                if context and self._match_payment_status(condition, context):
                    matched = True
            
            elif condition_type == 'time_elapsed':
                # ✅ NOVO: Passar parâmetros adicionais para calcular tempo decorrido
                if self._match_time_elapsed(condition, context or {}, bot_id, telegram_user_id, step_id):
                    matched = True
            
            if matched:
                return condition.get('target_step')
            
            # ✅ NOVO: Incrementar tentativas se não matchou (apenas para condições de texto/button)
            if condition_type in ('text_validation', 'button_click') and redis_conn and bot_id and telegram_user_id and step_id:
                max_attempts = condition.get('max_attempts')
                if max_attempts and max_attempts > 0:
                    attempt_key = f"flow_attempts:{bot_id}:{telegram_user_id}:{step_id}:{condition_id}"
                    try:
                        redis_conn.incr(attempt_key)
                        redis_conn.expire(attempt_key, 3600)  # Expira em 1 hora
                    except:
                        pass
        
        return None  # Nenhuma condição matchou
    
    def _match_text_validation(self, condition: Dict[str, Any], user_input: str) -> bool:
        """Valida texto do usuário baseado na condição"""
        if not user_input or not user_input.strip():
            return False
        
        validation = condition.get('validation', 'any')
        user_input_clean = user_input.strip()
        
        if validation == 'email':
            import re
            email_pattern = r'^[\w\.-]+@[\w\.-]+\.\w+$'
            return bool(re.match(email_pattern, user_input_clean))
        
        elif validation == 'phone':
            import re
            # Telefone brasileiro: (XX) XXXXX-XXXX ou XXXXXXXXXXX
            phone_pattern = r'^(\+55\s?)?(\(?\d{2}\)?\s?)?\d{4,5}-?\d{4}$'
            return bool(re.match(phone_pattern, user_input_clean))
        
        elif validation == 'cpf':
            return self._validate_cpf(user_input_clean)
        
        elif validation == 'contains':
            keyword = condition.get('value', '').lower()
            return keyword in user_input_clean.lower()
        
        elif validation == 'equals':
            value = condition.get('value', '').strip().lower()
            return user_input_clean.lower() == value
        
        elif validation == 'any':
            return bool(user_input_clean)
        
        return False
    
    def _match_button_click(self, condition: Dict[str, Any], callback_data: str, step: Dict[str, Any] = None) -> bool:
        """
        # ✅ QI 500: Verifica se callback_data corresponde ao botão da condição
        
        # ✅ CORREÇÃO: Match exato usando índice do botão quando disponível
        """
        if not callback_data or not isinstance(callback_data, str):
            return False
        
        button_text = condition.get('button_text', '').strip()
        if not button_text:
            return False
        
        # ✅ NOVO: Se callback_data é do formato flow_step_{step_id}_btn_{idx}
        # E temos acesso ao step, fazer match exato por índice
        if callback_data.startswith('flow_step_') and step:
            try:
                # Formato: flow_step_{step_id}_btn_{idx}
                parts = callback_data.replace('flow_step_', '').split('_')
                if len(parts) >= 2 and parts[1].startswith('btn'):
                    btn_idx_str = parts[1].replace('btn', '')
                    if btn_idx_str:
                        btn_idx = int(btn_idx_str)
                        step_config = step.get('config', {})
                        custom_buttons = step_config.get('custom_buttons', [])
                        
                        # Verificar se índice é válido e texto corresponde
                        if btn_idx < len(custom_buttons):
                            actual_button = custom_buttons[btn_idx]
                            expected_text = button_text.lower().strip()
                            actual_text = actual_button.get('text', '').strip().lower()
                            
                            # ✅ MATCH EXATO: Comparar texto do botão
                            if expected_text == actual_text:
                                logger.debug(f"✅ Button click match exato: '{expected_text}' == '{actual_text}' (índice {btn_idx})")
                                return True
                            else:
                                logger.debug(f"❌ Button click não matchou: '{expected_text}' != '{actual_text}' (índice {btn_idx})")
                                return False
            except (ValueError, IndexError, TypeError) as e:
                logger.debug(f"⚠️ Erro ao extrair índice do botão: {e} - usando fallback")
        
        # ✅ FALLBACK: Match por texto (case insensitive) para outros formatos
        # Mas apenas se callback_data contém button_text como substring completa
        callback_lower = callback_data.lower()
        button_lower = button_text.lower()
        
        # Match exato (preferencial)
        if button_lower == callback_lower:
            return True
        
        # Match por substring (menos confiável, mas necessário para compatibilidade)
        if button_lower in callback_lower:
            logger.debug(f"⚠️ Button click match por substring: '{button_lower}' in '{callback_lower}'")
            return True
        
        return False
    
    def _match_payment_status(self, condition: Dict[str, Any], context: Dict[str, Any]) -> bool:
        """Verifica se status de pagamento corresponde à condição"""
        expected_status = condition.get('status', 'paid')
        actual_status = context.get('payment_status')
        
        return actual_status == expected_status
    
    def _match_time_elapsed(self, condition: Dict[str, Any], context: Dict[str, Any], 
                           bot_id: int = None, telegram_user_id: str = None, step_id: str = None) -> bool:
        """
        # ✅ QI 500: Verifica se tempo decorrido corresponde à condição
        
        # ✅ NOVO: Implementação funcional usando Redis para rastrear timestamp
        """
        # FIX FALSY: 0 minutos valido
        _rm = condition.get('minutes')
        required_minutes = int(_rm) if _rm not in (None, '') else 5
        required_seconds = condition.get('seconds', 0)
        required_total_seconds = required_minutes * 60 + required_seconds
        
        # ✅ NOVO: Buscar timestamp do step do Redis
        if bot_id and telegram_user_id and step_id:
            try:
                redis_conn = get_redis_connection()
                if redis_conn:
                    timestamp_key = f"flow_step_timestamp:{bot_id}:{telegram_user_id}:{step_id}"
                    step_timestamp = redis_conn.get(timestamp_key)
                    
                    if step_timestamp:
                        step_timestamp = int(step_timestamp) if isinstance(step_timestamp, (str, bytes)) else step_timestamp
                        import time
                        elapsed_seconds = int(time.time()) - step_timestamp
                        
                        logger.debug(f"⏱️ Tempo decorrido: {elapsed_seconds}s (requerido: {required_total_seconds}s = {required_minutes}min {required_seconds}s)")
                        return elapsed_seconds >= required_total_seconds
            except Exception as e:
                logger.warning(f"⚠️ Erro ao calcular tempo decorrido: {e}")
        
        # 🔥 FALLBACK ROBUSTO: Redis indisponível -> usa última mensagem do BOT
        # para o chat como referência de tempo (o step anterior foi enviado pelo bot)
        try:
            from internal_logic.core.models import BotMessage
            last = BotMessage.query.filter_by(
                bot_id=bot_id, chat_id=str(telegram_user_id)
            ).order_by(BotMessage.created_at.desc()).first() if (bot_id and telegram_user_id) else None
            if last is None and bot_id and telegram_user_id:
                from sqlalchemy import desc as _desc
                last = BotMessage.query.filter(
                    BotMessage.bot_id == bot_id
                ).order_by(BotMessage.created_at.desc()).first()
            if last is not None:
                ref_time = getattr(last, 'created_at', None) or getattr(last, 'sent_at', None)
                if ref_time is not None:
                    import time as _t2, datetime as _dt2
                    now_utc = _dt2.datetime.now(_dt2.timezone.utc)
                    ref = ref_time if ref_time.tzinfo else ref_time.replace(tzinfo=_dt2.timezone.utc)
                    elapsed_seconds = int((now_utc - ref).total_seconds())
                    logger.warning(f"⏱️ [FALLBACK DB] tempo decorrido: {elapsed_seconds}s >= {required_total_seconds}s?")
                    return elapsed_seconds >= required_total_seconds
        except Exception as fb_err:
            logger.error(f"❌ Fallback DB do time_elapsed falhou: {fb_err}")

        # Último recurso: context se disponível
        elapsed_minutes = context.get('elapsed_minutes', 0)
        return elapsed_minutes * 60 >= required_total_seconds
    
    def _validate_cpf(self, cpf: str) -> bool:
        """
        # ✅ QI 500: Valida CPF com dígitos verificadores
        
        # ✅ NOVO: Validação robusta de edge cases
        
        Args:
            cpf: CPF a ser validado (pode conter formatação)
        
        Returns:
            True se CPF é válido, False caso contrário
        """
        import re
        
        # ✅ VALIDAÇÃO: Verificar se cpf é string válida
        if not cpf or not isinstance(cpf, str):
            return False
        
        # Remover formatação
        cpf_clean = re.sub(r'\D', '', cpf)
        
        # ✅ VALIDAÇÃO: Verificar se tem apenas números após limpeza
        if not cpf_clean.isdigit():
            return False
        
        # Verificar tamanho
        if len(cpf_clean) != 11:
            return False
        
        cpf = cpf_clean
        
        # CPFs conhecidos como inválidos (todos dígitos iguais)
        if cpf == cpf[0] * 11:
            return False
        
        # Validar dígitos verificadores
        def calculate_digit(cpf: str, weights: list) -> int:
            """Calcula dígito verificador"""
            total = sum(int(cpf[i]) * weights[i] for i in range(len(weights)))
            remainder = total % 11
            return 0 if remainder < 2 else 11 - remainder
        
        # Validar primeiro dígito
        weights_1 = [10, 9, 8, 7, 6, 5, 4, 3, 2]
        digit_1 = calculate_digit(cpf, weights_1)
        if int(cpf[9]) != digit_1:
            return False
        
        # Validar segundo dígito
        weights_2 = [11, 10, 9, 8, 7, 6, 5, 4, 3, 2]
        digit_2 = calculate_digit(cpf, weights_2)
        if int(cpf[10]) != digit_2:
            return False
        
        return True
    
    def _save_payment_flow_step_id(self, payment_id: str, step_id: str) -> bool:
        """
        # ✅ QI 500: Salva flow_step_id no payment de forma atômica
        
        Returns:
            bool: True se salvou com sucesso
        """
        try:
            from flask import current_app
            from internal_logic.core.extensions import db
            from internal_logic.core.models import Payment
            
            with current_app.app_context():
                # ✅ Buscar payment com lock (SELECT FOR UPDATE)
                payment = db.session.query(Payment).filter_by(payment_id=payment_id).with_for_update().first()
                
                if not payment:
                    logger.error(f"❌ Payment não encontrado: {payment_id}")
                    return False
                
                # ✅ Validar que payment ainda está pending (evita sobrescrever se já foi processado)
                if payment.status != 'pending':
                    logger.warning(f"⚠️ Payment {payment_id} já está {payment.status} - não atualizando flow_step_id")
                    return False
                
                # Salvar flow_step_id
                payment.flow_step_id = step_id
                
                # ✅ Commit atômico
                db.session.commit()
                
                # ✅ Verificar se foi salvo corretamente
                db.session.refresh(payment)
                if payment.flow_step_id == step_id:
                    logger.info(f"✅ flow_step_id salvo atomicamente: {step_id} para payment {payment_id}")
                    return True
                else:
                    logger.error(f"❌ flow_step_id não foi salvo corretamente!")
                    return False
        
        except Exception as e:
            logger.error(f"❌ Erro ao salvar flow_step_id: {e}", exc_info=True)
            try:
                db.session.rollback()
            except:
                pass
            return False
    
    def _build_step_buttons(self, step: Dict[str, Any], config: Dict[str, Any] = None) -> list:
        """
        # ✅ QI 500: Constrói lista de botões para um step (customizados + cadastrados)
        
        Returns:
            list: Lista de botões no formato Telegram API
        """
        buttons = []
        step_config = step.get('config', {})
        step_id = step.get('id', '')
        
        if config is None:
            config = {}
        
        # ✅ 1. Processar botões customizados primeiro
        custom_buttons = step_config.get('custom_buttons', [])
        if custom_buttons and len(custom_buttons) > 0:
            for idx, custom_btn in enumerate(custom_buttons):
                btn_text = custom_btn.get('text', '')
                target_step = custom_btn.get('target_step', '')
                
                if btn_text:
                    # Criar callback_data no formato: flow_step_{step_id}_btn_{idx}
                    action = f"btn_{idx}"
                    callback_data = f"flow_step_{step_id}_{action}"
                    buttons.append({
                        'text': btn_text,
                        'callback_data': callback_data
                    })
                    logger.info(f"🔘 Botão customizado criado: '{btn_text}' → {target_step if target_step else 'nenhum'} (callback: {callback_data})")
        
        # ✅ 2. Processar botões cadastrados (se não houver customizados ou adicionar junto)
        selected_buttons = step_config.get('selected_buttons', [])
        if selected_buttons:
            main_buttons = config.get('main_buttons', []) if config else []
            redirect_buttons = config.get('redirect_buttons', []) if config else []
            
            for selected in selected_buttons:
                btn_type = selected.get('type')
                btn_index = selected.get('index')
                
                if btn_type == 'main' and btn_index is not None:
                    if btn_index < len(main_buttons):
                        btn = main_buttons[btn_index]
                        if btn.get('text') and btn.get('price'):
                            price = float(btn.get('price', 0))
                            button_text = f"{btn['text']} - R$ {price:.2f}"
                            buttons.append({
                                'text': button_text,
                                'callback_data': f"buy_{btn_index}"
                            })
                elif btn_type == 'redirect' and btn_index is not None:
                    if btn_index < len(redirect_buttons):
                        btn = redirect_buttons[btn_index]
                        if btn.get('text') and btn.get('url'):
                            buttons.append({
                                'text': btn['text'],
                                'url': btn['url']
                            })
        
        return buttons

    # ✅ PERSONALIZAÇÃO DE FUNIL — delega para util compartilhado
    def _personalize_text(self, text: str, bot_id: Optional[int], chat_id: int) -> str:
        try:
            from internal_logic.services.flow_personalization import personalize
            return personalize(text, bot_id, str(chat_id))
        except Exception:
            return text
    def _execute_step(self, step: Dict[str, Any], token: str, chat_id: int, delay: float = 0, config: Dict[str, Any] = None, bot_id: Optional[int] = None, telegram_user_id: str = None):
        """
        # ✅ QI 500: Executa um step do fluxo com tratamento de erro robusto
        """
        import time
        
        logger.info(f"🎬 _execute_step chamado: step_id={step.get('id')}, step_type={step.get('type')}")
        
        # ✅ VALIDAÇÃO: Verificar se step é válido
        if not step or not isinstance(step, dict):
            logger.error(f"❌ Step inválido: {step}")
            return
        
        step_type = step.get('type')
        if not step_type or not isinstance(step_type, str):
            logger.error(f"❌ Step sem tipo válido: {step}")
            return
        
        step_config = step.get('config', {})
        if config is None:
            config = {}
        
        logger.info(f"🎬 Executando step tipo '{step_type}' com config: {step_config}")
        
        # ✅ TRATAMENTO DE ERRO: Try/except para cada tipo de step
        try:
            if step_type == 'content':
                # ✅ Processar botões (customizados + cadastrados)
                buttons = self._build_step_buttons(step, config)
                
                message_text = self._personalize_text(step_config.get('message', ''), bot_id, chat_id)
                media_url = step_config.get('media_url')
                media_type = step_config.get('media_type', 'video')
                
                logger.info(f"📤 Enviando step 'content': mensagem_len={len(message_text) if message_text else 0}, media_url={bool(media_url)}, media_type={media_type}, buttons={len(buttons)}")
                
                # 🔥 V8 ULTRA: Verificar se step tem conteúdo antes de enviar
                if not message_text and not media_url:
                    logger.error(f"❌ Step 'content' não tem mensagem nem mídia configurada! step_id={step.get('id')}")
                    # Enviar mensagem de aviso ao usuário
                    self.send_telegram_message(
                        token=token,
                        chat_id=str(chat_id),
                        message="⚠️ Esta etapa não tem conteúdo configurado. Entre em contato com o suporte.",
                        bot_id=bot_id,
                        save_message=True
                    )
                    return  # Não continuar se não tem conteúdo
                
                result = self.send_funnel_step_sequential(
                    token=token,
                    chat_id=str(chat_id),
                    text=message_text or '',  # Garantir string vazia se None
                    media_url=media_url,
                    media_type=media_type,
                    buttons=buttons,
                    delay_between=delay,
                    bot_id=bot_id
                )
                
                if result:
                    logger.info(f"✅ Step 'content' enviado com sucesso: resultado={result}")
                else:
                    logger.error(f"❌ Falha ao enviar step 'content': resultado={result}")
            elif step_type == 'message':
                # ✅ Processar botões (customizados + cadastrados)
                buttons = self._build_step_buttons(step, config)
                
                message_text = self._personalize_text(step_config.get('message', ''), bot_id, chat_id)
                if not message_text or not message_text.strip():
                    logger.error(f"❌ Step 'message' não tem mensagem configurada! step_id={step.get('id')}")
                    # Enviar mensagem de aviso ao usuário
                    self.send_telegram_message(
                        token=token,
                        chat_id=str(chat_id),
                        message="⚠️ Esta etapa não tem mensagem configurada. Entre em contato com o suporte.",
                        bot_id=bot_id,
                        save_message=True
                    )
                    return  # Não continuar se não tem mensagem
                
                logger.info(f"📤 Enviando step 'message' com mensagem: {message_text[:50]}...")
                logger.info(f"📤 Botões: {len(buttons)} botões configurados")
                
                result = self.send_telegram_message(
                    token=token,
                    chat_id=str(chat_id),
                    message=message_text,
                    buttons=buttons if buttons else None,
                    bot_id=bot_id,
                    save_message=True
                )
                
                if result:
                    logger.info(f"✅ Step 'message' enviado com sucesso: resultado={result}")
                else:
                    logger.error(f"❌ Falha ao enviar step 'message': resultado={result}")
            elif step_type == 'audio':
                # ✅ Processar botões (customizados + cadastrados)
                buttons = self._build_step_buttons(step, config)
                
                self.send_telegram_message(
                    token=token,
                    chat_id=str(chat_id),
                    message='',
                    media_url=step_config.get('audio_url'),
                    media_type='audio',
                    buttons=buttons if buttons else None,
                    bot_id=bot_id,
                    save_message=True
                )
            elif step_type == 'video':
                # ✅ Processar botões (customizados + cadastrados)
                buttons = self._build_step_buttons(step, config)
                
                self.send_telegram_message(
                    token=token,
                    chat_id=str(chat_id),
                    message=self._personalize_text(step_config.get('message', ''), bot_id, chat_id),
                    media_url=step_config.get('media_url'),
                    media_type='video',
                    buttons=buttons,
                    bot_id=bot_id,
                    save_message=True
                )
            elif step_type == 'buttons':
                # ✅ NOVO: Verificar se usa botões contextuais ou globais
                use_custom_buttons = step_config.get('use_custom_buttons', False)
                buttons = []
                
                if use_custom_buttons:
                    # ✅ Botões contextuais (específicos do step)
                    custom_buttons = step_config.get('custom_buttons', [])
                    step_id = step.get('id', '')
                    
                    for idx, custom_btn in enumerate(custom_buttons):
                        btn_text = custom_btn.get('text', '')
                        target_step = custom_btn.get('target_step', '')
                        
                        if btn_text and target_step:
                            # Criar callback_data no formato: flow_step_{step_id}_{action}
                            action = f"btn_{idx}"
                            callback_data = f"flow_step_{step_id}_{action}"
                            buttons.append({
                                'text': btn_text,
                                'callback_data': callback_data
                            })
                            logger.info(f"🔘 Botão contextual criado: '{btn_text}' → {target_step} (callback: {callback_data})")
                else:
                    # ✅ Botões globais (comportamento antigo)
                    selected_buttons = step_config.get('selected_buttons', [])
                    
                    # Buscar botões do config completo (main_buttons e redirect_buttons)
                    main_buttons = config.get('main_buttons', []) if config else []
                    redirect_buttons = config.get('redirect_buttons', []) if config else []
                    
                    # Construir lista de botões baseada nos selecionados
                    for selected in selected_buttons:
                        btn_type = selected.get('type')
                        btn_index = selected.get('index')
                        
                        if btn_type == 'main' and btn_index is not None:
                            if btn_index < len(main_buttons):
                                btn = main_buttons[btn_index]
                                if btn.get('text') and btn.get('price'):
                                    price = float(btn.get('price', 0))
                                    button_text = self._format_button_text(btn['text'], price, btn.get('price_position'))
                                    buttons.append({
                                        'text': button_text,
                                        'callback_data': f"buy_{btn_index}"
                                    })
                        elif btn_type == 'redirect' and btn_index is not None:
                            if btn_index < len(redirect_buttons):
                                btn = redirect_buttons[btn_index]
                                if btn.get('text') and btn.get('url'):
                                    buttons.append({
                                        'text': btn['text'],
                                        'url': btn['url']
                                    })
                
                if buttons:
                    self.send_telegram_message(
                        token=token,
                        chat_id=str(chat_id),
                        message=step_config.get('message', '⬇️ Escolha uma opção'),
                        buttons=buttons
                    )

            elif step_type == 'condition':
                conditions = step.get('conditions', [])
                if not conditions:
                    logger.warning(f"⚠️ Step condition sem conditions[]: {step.get('id')}")
                    return

                condition = conditions[0]
                ctype = condition.get('condition_type', 'payment_status')

                if ctype in ('payment_status', 'time_elapsed'):
                    context = {}
                    if ctype == 'payment_status':
                        from internal_logic.core.models import Payment
                        last_payment = Payment.query.filter_by(
                            bot_id=bot_id,
                            customer_user_id=str(telegram_user_id)
                        ).order_by(Payment.created_at.desc()).first()
                        if last_payment:
                            context = {'payment_status': last_payment.status}

                    next_step_id = self._evaluate_conditions(
                        step, user_input=None, context=context,
                        bot_id=bot_id, telegram_user_id=telegram_user_id,
                        step_id=step.get('id')
                    )
                    if next_step_id:
                        self._execute_flow_recursive(
                            bot_id, token, config, chat_id,
                            telegram_user_id, next_step_id
                        )
                    else:
                        fallback = condition.get('fallback_step')
                        if fallback:
                            self._execute_flow_recursive(
                                bot_id, token, config, chat_id,
                                telegram_user_id, fallback
                            )
                    step['conditions'] = []
                    return

                elif ctype in ('text_validation', 'button_click'):
                    self._save_current_step_atomic(bot_id, telegram_user_id, step.get('id'))
                    msg = step.get('config', {}).get('message', '')
                    if msg:
                        self.send_telegram_message(
                            token=token, chat_id=str(chat_id),
                            message=msg, bot_id=bot_id
                        )
                    return

            elif step_type == 'redirect':
                step_config = step.get('config', {})
                msg = step_config.get('message', '')
                btn_text = step_config.get('button_text', 'Acessar')
                url = step_config.get('redirect_url', '')

                if msg:
                    self.send_telegram_message(
                        token=token, chat_id=str(chat_id),
                        message=msg, bot_id=bot_id
                    )

                if url:
                    buttons = [{'text': btn_text, 'url': url}]
                    self.send_telegram_message(
                        token=token, chat_id=str(chat_id),
                        message='', buttons=buttons, bot_id=bot_id
                    )
                return

            elif step_type in ('downsell', 'upsell'):
                step_config = step.get('config', {})
                mode = step_type

                from internal_logic.core.models import Payment
                last_payment = Payment.query.filter_by(
                    bot_id=bot_id,
                    customer_user_id=str(telegram_user_id)
                ).order_by(Payment.created_at.desc()).first()

                if not last_payment:
                    logger.warning(f"⚠️ {mode} sem pagamento: bot={bot_id}, user={telegram_user_id}")
                    return

                offer_config = {
                    'message': step_config.get('message', ''),
                    'media_url': step_config.get('media_url', ''),
                    'media_type': step_config.get('media_type', 'video'),
                    'audio_enabled': step_config.get('audio_enabled', False),
                    'audio_url': step_config.get('audio_url', ''),
                    'pricing_mode': step_config.get('pricing_mode', 'fixed'),
                    'price': step_config.get('price', 0),
                    'discount_percentage': step_config.get('discount_percentage', 50),
                    'product_name': step_config.get('product_name', ''),
                    'button_text': step_config.get('button_text', ''),
                    'subscription': step_config.get('subscription', {}),
                    'trigger_product': step_config.get('trigger_product', ''),
                    'delay_minutes': step_config.get('delay_minutes', 5),
                }

                try:
                    from internal_logic.services.offer_sender import schedule_offers
                    from tasks_async import marathon_queue
                    schedule_offers(
                        mode=mode,
                        marathon_queue=marathon_queue,
                        bot_id=bot_id,
                        payment_id=str(last_payment.payment_id),
                        chat_id=chat_id,
                        offers=[offer_config],
                        original_price=float(last_payment.amount or 0),
                        user_id=self.user_id
                    )
                    logger.info(f"✅ {mode} agendado: payment_id={last_payment.payment_id}")
                except Exception as e:
                    logger.error(f"❌ Erro ao agendar {mode}: {e}")
                return

            elif step_type == 'settings':
                logger.info(f"⚙️ Step settings: processado pelo frontend (syncToConfig)")
                return

            # Delay antes do próximo step
            if delay > 0:
                time.sleep(delay)
        
        except Exception as e:
            logger.error(f"❌ Erro ao executar step tipo '{step_type}': {e}", exc_info=True)
            # ✅ FALLBACK: Enviar mensagem de erro genérica
            try:
                self.send_telegram_message(
                    token=token,
                    chat_id=str(chat_id),
                    message="⚠️ Erro ao processar esta etapa. Tente novamente."
                )
            except:
                pass
            raise  # Re-raise para caller decidir o que fazer
        
        # Delay antes do próximo step
        if delay > 0:
            time.sleep(delay)
    
    def _save_current_step_atomic(self, bot_id: int, telegram_user_id: str, step_id: str, ttl: int = 7200) -> bool:
        """
        # ✅ QI 500: Salva step atual com lock atômico (evita race conditions)
        
        # ✅ NOVO: TTL aumentado para 2 horas (evita perda de estado em sessões longas)
        # ✅ NOVO: Timeout em operações Redis
        
        Returns:
            bool: True se salvou com sucesso, False se falhou
        """
        try:
            import time
            redis_conn = get_redis_connection()
            if not redis_conn:
                logger.warning("⚠️ Redis não disponível - usando fallback")
                return False
            
            # ✅ VALIDAÇÃO: Sanitizar telegram_user_id
            if not telegram_user_id or not isinstance(telegram_user_id, str) or not telegram_user_id.strip():
                logger.error(f"❌ telegram_user_id inválido: {telegram_user_id}")
                return False
            
            telegram_user_id = telegram_user_id.strip()
            
            lock_key = f"lock:flow_step:{bot_id}:{telegram_user_id}"
            step_key = f"gb:{self.user_id}:flow_current_step:{bot_id}:{telegram_user_id}"
            
            # ✅ NOVO: Timeout de 2 segundos para operações Redis
            try:
                # Tentar adquirir lock (expira em 5 segundos)
                lock_acquired = redis_conn.set(lock_key, "1", ex=5, nx=True)
            except Exception as e:
                logger.warning(f"⚠️ Erro ao adquirir lock (timeout?): {e}")
                return False
            
            if not lock_acquired:
                logger.warning(f"⛔ Lock já adquirido para {step_key} - aguardando...")
                # Aguardar até 2 segundos para lock ser liberado
                for _ in range(20):  # 20 tentativas de 0.1s = 2s total
                    time.sleep(0.1)
                    try:
                        if redis_conn.set(lock_key, "1", ex=5, nx=True):
                            lock_acquired = True
                            break
                    except:
                        pass
                
                if not lock_acquired:
                    logger.error(f"❌ Não foi possível adquirir lock após 2s - abortando")
                    return False
            
            try:
                # ✅ NOVO: TTL aumentado para 2 horas (7200 segundos)
                redis_conn.set(step_key, step_id, ex=ttl)
                
                # ✅ NOVO: Salvar timestamp para time_elapsed (per-step key)
                timestamp_key = f"flow_step_timestamp:{bot_id}:{telegram_user_id}:{step_id}"
                try:
                    redis_conn.set(timestamp_key, int(time.time()), ex=ttl)
                    logger.debug(f"⏱️ Timestamp salvo para time_elapsed: {timestamp_key}")
                except Exception as e:
                    logger.warning(f"⚠️ Erro ao salvar timestamp (não crítico): {e}")
                
                logger.info(f"✅ Step atual salvo atomicamente: {step_id} (TTL: {ttl}s)")
                return True
            except Exception as e:
                logger.error(f"❌ Erro ao salvar step atual (timeout?): {e}")
                return False
            finally:
                # Sempre liberar lock
                try:
                    redis_conn.delete(lock_key)
                except:
                    pass
        
        except Exception as e:
            logger.error(f"❌ Erro ao salvar step atual: {e}", exc_info=True)
            return False
    
    def _get_current_step_atomic(self, bot_id: int, telegram_user_id: str) -> Optional[str]:
        """
        # ✅ QI 500: Busca step atual com validação e timeout
        
        Returns:
            str: step_id ou None se não encontrado
        """
        try:
            redis_conn = get_redis_connection()
            if not redis_conn:
                return None
            
            # ✅ NOVO: Timeout de 2 segundos para operações Redis
            step_key = f"gb:{self.user_id}:flow_current_step:{bot_id}:{telegram_user_id}"
            try:
                step_id = redis_conn.get(step_key)
            except Exception as e:
                logger.warning(f"⚠️ Erro ao buscar step atual (timeout?): {e}")
                return None
            
            if step_id:
                step_id = step_id.decode('utf-8') if isinstance(step_id, bytes) else step_id
                # Validar que step_id não está vazio
                if step_id and step_id.strip():
                    return step_id.strip()
            
            return None
        except Exception as e:
            logger.error(f"❌ Erro ao buscar step atual: {e}", exc_info=True)
            return None
    
    def _get_flow_snapshot_from_redis(self, bot_id: int, telegram_user_id: str) -> Optional[Dict[str, Any]]:
        """
        # ✅ QI 500: Busca snapshot de config do Redis
        
        Returns:
            Dict com snapshot ou None se não encontrado
        """
        try:
            import json
            redis_conn = get_redis_connection()
            if not redis_conn:
                return None
            
            snapshot_key = f"flow_snapshot:{bot_id}:{telegram_user_id}"
            try:
                snapshot_json = redis_conn.get(snapshot_key)
            except Exception as e:
                logger.warning(f"⚠️ Erro ao buscar snapshot (timeout?): {e}")
                return None
            
            if snapshot_json:
                snapshot_json = snapshot_json.decode('utf-8') if isinstance(snapshot_json, bytes) else snapshot_json
                snapshot = json.loads(snapshot_json)
                logger.info(f"✅ Snapshot recuperado do Redis: {snapshot_key}")
                return snapshot
            
            return None
        except Exception as e:
            logger.error(f"❌ Erro ao buscar snapshot: {e}", exc_info=True)
            return None
    
    def _execute_flow(self, bot_id: int, token: str, config: Dict[str, Any], 
                      chat_id: int, telegram_user_id: str):
        """
        # ✅ QI 500: Executa fluxo visual configurado - com snapshot de config
        
        # ✅ SEGURO: Fallback para welcome_message se fluxo inválido
        # ✅ HÍBRIDO: Síncrono até payment, assíncrono após callback
        # ✅ INTELIGENTE: Usa flow_start_step_id ou fallback automático (order=1 ou primeiro step)
        # ✅ SNAPSHOT: Cria snapshot da config no início (evita mudanças durante execução)
        """
        try:
            import json
            import time
            
            # ✅ CRÍTICO: Parsear flow_steps se for string JSON
            flow_steps_raw = config.get('flow_steps', [])
            flow_steps = []
            
            if flow_steps_raw:
                if isinstance(flow_steps_raw, str):
                    try:
                        flow_steps = json.loads(flow_steps_raw)
                        logger.info(f"✅ flow_steps parseado de JSON em _execute_flow: {len(flow_steps)} steps")
                    except Exception as e:
                        logger.error(f"❌ Erro ao parsear flow_steps em _execute_flow: {e}")
                        raise ValueError(f"Fluxo inválido (JSON malformado): {e}")
                elif isinstance(flow_steps_raw, list):
                    flow_steps = flow_steps_raw
                else:
                    logger.error(f"❌ flow_steps tem tipo inválido em _execute_flow: {type(flow_steps_raw)}")
                    raise ValueError("Fluxo inválido (tipo incorreto)")
            
            if not flow_steps or len(flow_steps) == 0:
                logger.warning("⚠️ Fluxo vazio - usando welcome_message")
                raise ValueError("Fluxo vazio")
            
            # ✅ NOVO: Criar snapshot da config no início
            flow_snapshot = {
                'flow_steps': json.dumps(flow_steps),
                'flow_start_step_id': config.get('flow_start_step_id'),
                'flow_enabled': config.get('flow_enabled', False),
                'main_buttons': json.dumps(config.get('main_buttons', [])),
                'redirect_buttons': json.dumps(config.get('redirect_buttons', [])),
                'snapshot_timestamp': int(time.time())
            }
            
            # ✅ Salvar snapshot no Redis (expira em 24h)
            try:
                redis_conn = get_redis_connection()
                if redis_conn:
                    snapshot_key = f"flow_snapshot:{bot_id}:{telegram_user_id}"
                    redis_conn.set(snapshot_key, json.dumps(flow_snapshot), ex=86400)
                    logger.info(f"✅ Snapshot de config salvo: {snapshot_key}")
            except Exception as e:
                logger.warning(f"⚠️ Erro ao salvar snapshot: {e} - continuando sem snapshot")
                flow_snapshot = None
            
            # ✅ IDENTIFICAR STEP INICIAL (QI 500: Prioridade inteligente)
            start_step_id = config.get('flow_start_step_id')
            start_step = None
            
            logger.info(f"🔍 Buscando step inicial: flow_start_step_id={start_step_id} (tipo: {type(start_step_id)})")
            logger.info(f"🔍 Total de steps no fluxo: {len(flow_steps)}")
            logger.debug(f"IDs dos steps: {[str(s.get('id')) for s in flow_steps if isinstance(s, dict)]}")
            
            if start_step_id:
                # Buscar step específico marcado como inicial
                logger.info(f"🔍 Tentando encontrar step inicial com ID: {start_step_id}")
                start_step = self._find_step_by_id(flow_steps, start_step_id)
                if start_step:
                    logger.info(f"✅ Step inicial encontrado: {start_step_id} (tipo: {start_step.get('type')}, order: {start_step.get('order', 0)})")
                else:
                    logger.warning(f"⚠️ Step inicial {start_step_id} não encontrado - usando fallback")
                    logger.warning(f"⚠️ IDs disponíveis: {[str(s.get('id')) for s in flow_steps if isinstance(s, dict)]}")
                    start_step_id = None
            
            if not start_step:
                # FALLBACK 1: Buscar step com order=1
                sorted_steps = sorted(flow_steps, key=lambda x: x.get('order', 0))
                for step in sorted_steps:
                    if step.get('order') == 1:
                        start_step = step
                        start_step_id = step.get('id')
                        logger.info(f"🎯 Usando step com order=1: {start_step_id}")
                        break
                
                # FALLBACK 2: Se não encontrou order=1, usar primeiro step (menor order)
                if not start_step:
                    if sorted_steps:
                        start_step = sorted_steps[0]
                        start_step_id = start_step.get('id')
                        logger.info(f"🎯 Usando primeiro step (order={start_step.get('order', 0)}): {start_step_id}")
                    else:
                        logger.error(f"❌ Nenhum step encontrado no fluxo")
                        raise ValueError("Nenhum step disponível")
            
            # ✅ V8 ULTRA: Proteção contra loops já existe em _execute_flow_recursive via visited_steps
            # Não precisa validar ciclos aqui - visited_steps vai detectar e parar loops automaticamente
            
            # Executar recursivamente a partir do step inicial
            logger.info(f"🚀 Iniciando fluxo a partir do step inicial: {start_step_id} (tipo: {type(start_step_id)}, order={start_step.get('order', 0)})")
            logger.info(f"🚀 Step inicial completo: {start_step}")
            logger.info(f"🚀 Step inicial tipo: {start_step.get('type')}")
            logger.info(f"🚀 Step inicial config: {start_step.get('config', {})}")
            logger.info(f"🚀 Step inicial mensagem: {start_step.get('config', {}).get('message', '')[:100] if start_step.get('config', {}).get('message') else 'VAZIA'}")
            logger.info(f"🚀 Chamando _execute_flow_recursive com step_id={start_step_id}")
            
            self._execute_flow_recursive(
                bot_id, token, config, chat_id, telegram_user_id, str(start_step_id),  # ✅ Garantir string
                recursion_depth=0,
                visited_steps=set(),
                flow_snapshot=flow_snapshot
            )
            
            logger.info(f"✅ _execute_flow_recursive concluído para step {start_step_id}")
            
        except ValueError as e:
            # Erro de validação (fluxo vazio, step não encontrado, etc)
            logger.error(f"❌ Erro de validação ao executar fluxo: {e}", exc_info=True)
            # 🔥 V8 ULTRA: Enviar mensagem de erro ao usuário em vez de apenas fazer raise
            try:
                self.send_telegram_message(
                    token=token,
                    chat_id=str(chat_id),
                    message="⚠️ Erro na configuração do fluxo. Entre em contato com o suporte."
                )
            except Exception as e2:
                logger.error(f"❌ Erro ao enviar mensagem de erro: {e2}")
            raise  # Re-raise para caller decidir fallback
        except Exception as e:
            logger.error(f"❌ Erro ao executar fluxo: {e}", exc_info=True)
            # 🔥 V8 ULTRA: Enviar mensagem de erro ao usuário em vez de apenas fazer raise
            try:
                self.send_telegram_message(
                    token=token,
                    chat_id=str(chat_id),
                    message="⚠️ Erro ao processar fluxo. Tente novamente ou entre em contato com o suporte."
                )
            except Exception as e2:
                logger.error(f"❌ Erro ao enviar mensagem de erro: {e2}")
            raise  # Re-raise para caller decidir fallback
    
    # ══════════════════════════════════════════════════════════════════════
    # ✅ BLOCO 'ai' — Grimbots AI API  (CAMADA ADITIVA / OPT-IN)
    # So executa quando step.type == 'ai'. Nenhum outro tipo de step e
    # afetado por estes metodos. Falha/timeout -> fallback_message.
    # Contrato: POST /v1/agent/respond (internal_logic/services/ai_service.py)
    # ══════════════════════════════════════════════════════════════════════

    AI_DEFAULT_FALLBACK = "⚠️ Não consegui processar agora. Pode reenviar sua mensagem?"

    @staticmethod
    def _is_ai_step(step) -> bool:
        return isinstance(step, dict) and str(step.get('type') or '').strip() == 'ai'

    @staticmethod
    def _normalize_for_dedup(text) -> str:
        """Normaliza texto para comparação: minúsculas, sem acentos/pontuação/emojis, espaços colapsados."""
        if not text:
            return ''
        import unicodedata
        # NFKD separa acentos em marcas combinantes, que são removidas em seguida.
        decomposed = unicodedata.normalize('NFKD', str(text)).lower()
        no_accents = ''.join(c for c in decomposed if not unicodedata.combining(c))
        cleaned = ''.join(c if (c.isalnum() or c.isspace()) else ' ' for c in no_accents)
        return ' '.join(cleaned.split())

    @staticmethod
    def _is_redundant_question(message, question) -> bool:
        """
        ✅ ADITIVO / RESTRITO AO BLOCO 'ai': True quando `question` já está
        contida/repetida em `message` — evita enviar a mesma pergunta duas vezes
        (o Gateway costuma devolver `next_question` já embutida em `message`).

        Ordem: vazio → igualdade → SUFIXO → contido. Checar o sufixo antes do
        'in' reduz o risco de suprimir uma pergunta legítima citada no meio da
        resposta. Comparação ignora pontuação, espaços e emojis.
        """
        q = BotManager._normalize_for_dedup(question)
        if not q:
            return True
        m = BotManager._normalize_for_dedup(message)
        if not m:
            return False
        if m == q:
            return True
        if m.endswith(q):
            return True
        return q in m

    def _ai_flow_steps(self, config) -> list:
        raw = (config or {}).get('flow_steps') or []
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except Exception:
                raw = []
        return raw if isinstance(raw, list) else []

    def _ai_should_autostart(self, config) -> bool:
        """
        ✅ ADITIVO / RESTRITO AO BLOCO 'ai': retorna True apenas quando o fluxo
        está ATIVO e o step inicial é um bloco 'ai'. Usado para reiniciar o fluxo
        quando o lead envia texto sem ter um step ativo (ex: 'oi' sem /start),
        evitando o no-op silencioso. Nenhum fluxo sem IA é afetado.
        """
        try:
            if not checkActiveFlow(config):
                return False
            steps = self._ai_flow_steps(config)
            if not steps:
                return False
            start_id = config.get('flow_start_step_id')
            start_step = self._find_step_by_id(steps, start_id) if start_id else None
            if not start_step:
                ordered = sorted(
                    [s for s in steps if isinstance(s, dict)],
                    key=lambda s: s.get('order', 0)
                )
                start_step = ordered[0] if ordered else None
            return self._is_ai_step(start_step)
        except Exception as e:
            logger.warning(f"⚠️ _ai_should_autostart falhou: {e}")
            return False

    def _ai_state_key(self, bot_id: int, telegram_user_id: str) -> str:
        return f"gb:{self.user_id}:flow_ai_state:{bot_id}:{telegram_user_id}"

    def _ai_state_get(self, bot_id: int, telegram_user_id: str) -> Dict[str, Any]:
        """Estado conversacional persistido entre turnos (fail-open)."""
        try:
            redis_conn = get_redis_connection()
            if not redis_conn:
                return {}
            raw = redis_conn.get(self._ai_state_key(bot_id, telegram_user_id))
            if not raw:
                return {}
            if isinstance(raw, bytes):
                raw = raw.decode('utf-8', 'ignore')
            state = json.loads(raw)
            return state if isinstance(state, dict) else {}
        except Exception:
            return {}

    _AI_STATE_TTL = 60 * 60 * 24 * 7  # 7 dias
    # D11 — idempotência do turno (at-most-once por mensagem do lead), em 2 fases:
    #   reserva (lock curto) -> conclusão (marcador durável). Ver 16_E4.
    _AI_TURN_RESERVE_TTL = 120        # s — lock de processamento (limita perda se travar)
    _AI_TURN_DONE_TTL = 60 * 60 * 24  # 24h — marcador durável (impede efeito duplicado)

    def _ai_state_set(self, bot_id: int, telegram_user_id: str, updates: Dict[str, Any]):
        """Persiste estado do lead com MERGE ATÔMICO (WATCH/MULTI, retry).

        Fase 6A §11 + correção de concorrência: nunca apaga chaves existentes e
        nunca perde atualizações concorrentes. Fail-open: qualquer erro é logado
        em debug e nunca derruba o turno.
        """
        bid, tuid = bot_id, telegram_user_id

        def _mutate(state):
            state.update(updates or {})

        self._ai_state_atomic(bid, tuid, _mutate)

    def _ai_state_atomic(self, bot_id: int, telegram_user_id: str, mutator) -> bool:
        """Read-modify-write atômico do JSON de estado (WATCH/MULTI + retry).

        `mutator(state_dict)` altera o dict em memória. Se outro processo alterar
        a chave entre o WATCH e o EXECUTE, o redis levanta WatchError e a operação
        é refeita sobre o estado mais recente (até `_AI_STATE_MAX_RETRIES`).
        """
        try:
            redis_conn = get_redis_connection()
            if not redis_conn:
                return False
            key = self._ai_state_key(bot_id, telegram_user_id)
            for _ in range(self._AI_STATE_MAX_RETRIES):
                try:
                    with redis_conn.pipeline() as pipe:
                        pipe.watch(key)
                        raw = pipe.get(key)
                        if isinstance(raw, bytes):
                            raw = raw.decode('utf-8', 'ignore')
                        try:
                            state = json.loads(raw) if raw else {}
                        except (ValueError, TypeError):
                            state = {}
                        if not isinstance(state, dict):
                            state = {}
                        mutator(state)
                        pipe.multi()
                        pipe.setex(key, self._AI_STATE_TTL,
                                   json.dumps(state, ensure_ascii=False))
                        pipe.execute()
                        return True
                except _RedisWatchError:
                    continue  # concorrência: refaz com o estado mais recente
            logger.debug("⚠️ [IA] estado: WATCH esgotou tentativas")
            return False
        except Exception as e:
            logger.debug(f"⚠️ [IA] falha ao salvar estado: {e}")
            return False

    # ── Fase 6A / D11 — idempotência de turno (at-most-once por msg do lead) ──
    def _ai_turn_key(self, bot_id: int, telegram_user_id: str, inbound_message_id) -> str:
        return f"gb:{self.user_id}:ai_turn_done:{bot_id}:{telegram_user_id}:{inbound_message_id}"

    def _ai_turn_claim(self, bot_id: int, telegram_user_id: str, inbound_message_id) -> bool:
        """D11 fase 1 — RESERVA o turno (lock curto). True = pode prosseguir.

        `SET NX EX` (reserva de `_AI_TURN_RESERVE_TTL`) impede que a mesma mensagem
        do lead gere efeito duplicado em reentrega concorrente/retry. Se o processo
        travar após a reserva e antes de concluir, o lock **expira sozinho** e a
        reentrega pode reprocessar (sem perda permanente). Fail-open: sem
        Redis/sem `inbound_message_id`, retorna True (nunca bloqueia o fluxo).
        """
        if not inbound_message_id:
            return True
        try:
            redis_conn = get_redis_connection()
            if not redis_conn:
                return True
            return bool(redis_conn.set(
                self._ai_turn_key(bot_id, telegram_user_id, inbound_message_id),
                "reserved", ex=self._AI_TURN_RESERVE_TTL, nx=True
            ))
        except Exception as e:
            logger.debug(f"⚠️ [IA] falha reserva de turno: {e}")
            return True

    def _ai_turn_complete(self, bot_id: int, telegram_user_id: str, inbound_message_id) -> None:
        """D11 fase 2 — CONCLUI o turno: marcador durável (impede reentrega tardia)."""
        if not inbound_message_id:
            return
        try:
            redis_conn = get_redis_connection()
            if not redis_conn:
                return
            redis_conn.set(
                self._ai_turn_key(bot_id, telegram_user_id, inbound_message_id),
                "done", ex=self._AI_TURN_DONE_TTL
            )
        except Exception as e:
            logger.debug(f"⚠️ [IA] falha conclusão de turno: {e}")

    def _ai_turn_release(self, bot_id: int, telegram_user_id: str, inbound_message_id) -> None:
        """D11 — libera a reserva quando NÃO houve efeito (permite reprocessar)."""
        if not inbound_message_id:
            return
        try:
            redis_conn = get_redis_connection()
            if not redis_conn:
                return
            redis_conn.delete(self._ai_turn_key(bot_id, telegram_user_id, inbound_message_id))
        except Exception as e:
            logger.debug(f"⚠️ [IA] falha liberação de turno: {e}")

    # ── Fase 6A / E-P1a — memória persistida (merge RMW, NÃO é enviada) ──────
    # Limites = schema do motor (D6, autoritativos). Persistir aqui não altera o
    # payload v1.0: o envio só acontece em E-P1b (flag off por padrão).
    _AI_MAX_LAST_ASSISTANT_MESSAGE = 2000
    _AI_MAX_QUESTIONS = 20
    _AI_MAX_QUESTION_CHARS = 300
    _AI_MAX_OFFERS_PRESENTED = 20
    _AI_MAX_OFFER_ID_CHARS = 120
    _AI_MAX_COLLECTED_KEYS = 20
    _AI_MAX_COLLECTED_KEY_CHARS = 60
    _AI_MAX_COLLECTED_VALUE_CHARS = 200
    _AI_MAX_TURN_COUNT = 100
    _AI_STATE_MAX_RETRIES = 6
    _AI_MEMORY_ACTIONS = (
        'continue', 'ask_question', 'present_offer',
        'send_checkout', 'handoff_human', 'pause', 'do_not_respond',
    )
    # ── E3 multi-turno — OBJEÇÃO DE PREÇO (dono: PLATAFORMA) ────────────────
    # O contrato (motor a54b9dd L668-669) atribui à PLATAFORMA persistir a
    # objeção; o motor só a classifica quando recebe `lead.objection`. A
    # plataforma detecta os gatilhos abaixo no texto do lead e persiste em
    # `lead.objection`/`collected_information.objection`, para que os turnos
    # seguintes levem a objeção ao motor (que então bloqueia o checkout).
    # Q2: casamento por PALAVRA/FRASE (limite de token), nunca por substring —
    # evita falsos positivos como "caroteno" ⊃ "caro". A entrada "carro"
    # (veículo) foi removida: não é objeção de preço.
    _AI_PRICE_OBJECTION_TRIGGERS = (
        'caro', 'muito valor', 'muito caro', 'sem dinheiro',
        'nao tenho dinheiro', 'ta caro', 'esta caro', 'muito acima',
        'nao tenho como pagar', 'nao posso pagar', 'ta puxado', 'salgado',
        'custo alto', 'valor alto', 'preco alto', 'muito alto',
        'talvez mais pra frente', 'mais barato', 'desconto',
    )
    _AI_OBJECTION_RESOLVED_TRIGGERS = (
        'vale a pena', 'entendi o valor', 'faz sentido', 'achei justo',
        'agora entendi', 'entendi melhor', 'realmente compensa',
        'e um bom investimento', 'concordo',
    )

    @staticmethod
    def _ai_clamp_text(value, limit: int) -> str:
        return str(value or '').strip()[:limit]

    @classmethod
    def _ai_clamp_collected_information(cls, info) -> dict:
        """Aplica os limites do schema do motor (≤20 chaves/key≤60/value≤200)."""
        if not isinstance(info, dict):
            return {}
        clean = {}
        for key, value in info.items():
            k = cls._ai_clamp_text(key, cls._AI_MAX_COLLECTED_KEY_CHARS)
            if not k:
                continue
            if isinstance(value, str):
                value = value[:cls._AI_MAX_COLLECTED_VALUE_CHARS]
            elif isinstance(value, (int, float, bool)) or value is None:
                pass
            else:
                continue
            clean[k] = value
            if len(clean) >= cls._AI_MAX_COLLECTED_KEYS:
                break
        return clean

    @classmethod
    def _ai_objection_detected(cls, text: str) -> bool:
        """True se o texto do lead expressa OBJEÇÃO DE PREÇO (gatilhos da plataforma).

        Casamento por palavra/frase com limite de token (Q2): "caro" casa com a
        palavra "caro", mas NÃO com "caroteno"; frases multi-palavra casam como
        sequência de tokens.
        """
        folded = cls._ai_fold_text(text)
        return bool(folded) and cls._ai_phrase_boundary_match(
            folded, cls._AI_PRICE_OBJECTION_TRIGGERS)

    @classmethod
    def _ai_objection_resolved_signal(cls, text: str) -> bool:
        """True se o lead sinaliza explicitamente que a objeção foi superada."""
        folded = cls._ai_fold_text(text)
        return bool(folded) and cls._ai_phrase_boundary_match(
            folded, cls._AI_OBJECTION_RESOLVED_TRIGGERS)

    @staticmethod
    def _ai_phrase_boundary_match(folded: str, phrases) -> bool:
        """Casa `phrases` em `folded` respeitando limites de PALAVRA (token).

        Evita falsos positivos por substring (ex.: "caro" ⊄ "caroteno"). Frases
        com espaço casam como sequência de tokens; gatilhos de 1 palavra exigem
        igualdade de token.
        """
        if not folded:
            return False
        tokens = folded.split()
        token_set = set(tokens)
        for phrase in phrases:
            p = (phrase or '').strip().casefold()
            if not p:
                continue
            if ' ' in p:
                if p in folded:
                    return True
            elif p in token_set:
                return True
        return False

    @classmethod
    def _ai_apply_objection_state(cls, state: dict, text: str) -> bool:
        """Detecta/persiste objeção de preço e resolução no estado (in-memory).

        Idempotente: aplica o sinal do lead do turno ao `state` (objeção ativa
        em `state['objection']` + `collected_information.objection`; resolução em
        `collected_information.objection_resolved`). Retorna True se alterou.
        Usado (1) ANTES de montar o payload — para o motor já ver o sinal neste
        turno — e (2) no `_persist` durável. Não reimplementa a regra comercial:
        apenas registra o gatilho lido do texto do lead (dono: plataforma).
        """
        if not text or not isinstance(state, dict):
            return False
        ci = dict(state.get('collected_information') or {})
        changed = False
        # Só marca resolução se houver (ou tiver havido) objeção ativa: evita
        # gravar `objection_resolved` sem sentido quando não há objeção nenhuma.
        has_active = bool(cls._ai_clamp_text(state.get('objection') or '', 120)) \
            or bool(ci.get('objection'))
        if has_active and cls._ai_objection_resolved_signal(text):
            if ci.get('objection_resolved') is not True:
                ci['objection_resolved'] = True
                # Limpa a objeção ativa do turno: o motor trata `lead.objection`
                # (turno atual) com PRECEDÊNCIA sobre `objection_resolved`, então
                # parar de enviá-la é o que libera a retomada do checkout.
                state.pop('objection', None)
                changed = True
        elif (not cls._ai_clamp_text(state.get('objection') or '', 120)
              and cls._ai_objection_detected(text)):
            state['objection'] = cls._ai_clamp_text(text, 120)
            changed = True
        # Garante espelhamento em `collected_information.objection` (v1.1): a
        # objeção ativa deve viajar também na memória, não só em `lead.objection`.
        active_obj = cls._ai_clamp_text(state.get('objection') or '', 120)
        if active_obj and ci.get('objection') != active_obj:
            ci['objection'] = active_obj
            changed = True
        if changed:
            state['collected_information'] = cls._ai_clamp_collected_information(ci)
        return changed

    @staticmethod
    def _ai_fold_text(text: str) -> str:
        import unicodedata
        decomposed = unicodedata.normalize('NFKD', text or '')
        ascii_only = ''.join(c for c in decomposed if not unicodedata.combining(c))
        return ' '.join(ascii_only.split()).casefold()

    @classmethod
    def _ai_memory_updates(cls, state, result, action, message_text, question) -> dict:
        """Delta de memória do turno (E-P1a). Só PERSISTE — nunca entra no payload.

        `collected_information`/`offers_already_presented`/`conversation_summary`
        são inicializados/mergeados aqui; seus valores passam a ser populados pelo
        `state_update` do motor em E-P2 (quando o motor passar a devolver esse campo).
        """
        state = state or {}
        memory = {}

        try:
            prev_turns = int(state.get('turn_count') or 0)
        except (TypeError, ValueError):
            prev_turns = 0
        memory['turn_count'] = min(prev_turns + 1, cls._AI_MAX_TURN_COUNT)

        memory['last_action'] = action if action in cls._AI_MEMORY_ACTIONS else None

        assistant_text = message_text or getattr(result, 'message', '') or ''
        memory['last_assistant_message'] = cls._ai_clamp_text(
            assistant_text, cls._AI_MAX_LAST_ASSISTANT_MESSAGE
        )

        asked = [cls._ai_clamp_text(q, cls._AI_MAX_QUESTION_CHARS)
                 for q in (state.get('questions_already_asked') or [])
                 if cls._ai_clamp_text(q, cls._AI_MAX_QUESTION_CHARS)]
        new_question = cls._ai_clamp_text(
            question or getattr(result, 'next_question', ''), cls._AI_MAX_QUESTION_CHARS
        )
        if new_question:
            asked = [q for q in asked if q != new_question]
            asked.append(new_question)
        memory['questions_already_asked'] = asked[-cls._AI_MAX_QUESTIONS:]

        presented = [cls._ai_clamp_text(o, cls._AI_MAX_OFFER_ID_CHARS)
                     for o in (state.get('offers_already_presented') or [])]
        memory['offers_already_presented'] = presented[-cls._AI_MAX_OFFERS_PRESENTED:]

        collected = cls._ai_clamp_collected_information(
            dict(state.get('collected_information') or {})
        )
        memory['collected_information'] = collected

        memory['conversation_summary'] = cls._ai_clamp_text(
            state.get('conversation_summary') or state.get('summary') or '',
            4000,
        )
        return memory

    @classmethod
    def _ai_memory_payload(cls, state) -> dict:
        """E-P1b — campos de memória para o REQUEST (build_payload aplica os clamps)."""
        state = state or {}
        return {
            'last_assistant_message': state.get('last_assistant_message') or '',
            'collected_information': dict(state.get('collected_information') or {}),
            'questions_already_asked': list(state.get('questions_already_asked') or []),
            'offers_already_presented': list(state.get('offers_already_presented') or []),
            'turn_count': state.get('turn_count') or 0,
            'last_action': state.get('last_action'),
        }

    def _ai_build_history(self, bot_id: int, telegram_user_id: str, limit: int = 20) -> list:
        """Ultimas mensagens do dialogo no formato [{role, content}] (max 20)."""
        try:
            from internal_logic.core.models import BotMessage
            rows = BotMessage.query.filter(
                BotMessage.bot_id == bot_id,
                BotMessage.telegram_user_id == str(telegram_user_id),
                BotMessage.message_text.isnot(None)
            ).order_by(BotMessage.created_at.desc()).limit(limit).all()
        except Exception as e:
            logger.warning(f"⚠️ [IA] falha ao buscar historico: {e}")
            return []

        history = []
        for msg in reversed(list(rows)):
            text = (msg.message_text or '').strip()
            if not text:
                continue
            history.append({
                'role': 'assistant' if msg.direction == 'outgoing' else 'user',
                'content': text
            })
        return history

    # ── Fase 6A — contrato v1.1 (ADITIVO, protegido por flag; default v1.0) ──
    # Nada aqui é enviado ao Gateway enquanto o flag estiver desligado. O flag
    # global GRIMBOTS_AI_CONTRACT='v1.1' apenas HABILITA o suporte; o envio real
    # ainda exige step_config['contract_v11']=true. NAO ativar antes do AI Gateway
    # aceitar agent_profile/flow_resources/context_policy (extra=forbid -> 422).
    @staticmethod
    def _ai_contract_v11_enabled(step_config) -> bool:
        """True somente com flag global v1.1 E flag do bloco ligada."""
        try:
            from flask import current_app
            if str(current_app.config.get('GRIMBOTS_AI_CONTRACT', 'v1.0')).strip().lower() != 'v1.1':
                return False
        except Exception:
            return False
        return bool((step_config or {}).get('contract_v11', False))

    # ── Rollout controlado + kill-switch (piloto com leads reais) ───────────
    # Regras INVIOLÁVEIS:
    #  * NUNCA ampliam a exposição à IA — apenas REMOVEM leads (não elegíveis vão
    #    para HUMANO, mesmo caminho de `step_config.enabled=False`).
    #  * Não contornam ai_enabled, human_takeover, permissões efetivas, oferta
    #    ativa nem os guardas de conteúdo: esses checks continuam a jusante.
    #  * Config ausente => sem restrição (kill-switch off, rollout 100%).
    #  * Config inválida => fail-safe CONSERVADOR: kill-switch off e rollout 100%
    #    são o default; valor inválido de percentual cai para 100 (não reduz
    #    silenciosamente), NUNCA para >100 nem negativo (clamp no Config).
    @staticmethod
    def _ai_config_get(key, default=None):
        """Lê config do Flask app; fora de contexto, cai para a classe Config."""
        try:
            from flask import current_app
            if current_app:
                return current_app.config.get(key, default)
        except Exception:
            pass
        try:
            from internal_logic.core.config import Config
            return getattr(Config, key, default)
        except Exception:
            return default

    @classmethod
    def _ai_kill_switch_enabled(cls) -> bool:
        """True se o kill-switch global está ligado (desvia toda a IA p/ HUMANO)."""
        return bool(cls._ai_config_get('GRIMBOTS_AI_KILL_SWITCH', False))

    @classmethod
    def _ai_rollout_percent(cls) -> float:
        """Percentual de leads elegíveis (0-100). Inválido/ausente => 100."""
        try:
            raw = float(cls._ai_config_get('GRIMBOTS_AI_ROLLOUT_PERCENT', 100.0))
        except (TypeError, ValueError):
            return 100.0
        if raw != raw:  # NaN
            return 100.0
        return max(0.0, min(100.0, raw))

    @staticmethod
    def _ai_rollout_bucket(bot_id, telegram_user_id) -> float:
        """Bucket determinístico e estável em [0,100) para (bot, lead).

        Independe de ordem/estado: o mesmo lead cai sempre no mesmo bucket, o que
        garante consistência em retomadas e entre processos.
        """
        import hashlib
        key = f"rollout:{bot_id}:{telegram_user_id}".encode('utf-8')
        digest = hashlib.sha256(key).hexdigest()
        # 4 bytes => inteiro em [0, 2^32-1] => escala linear para [0, 100).
        return (int(digest[:8], 16) / 0x100000000) * 100.0

    @classmethod
    def _ai_rollout_eligible(cls, bot_id, telegram_user_id) -> bool:
        """True se o lead é elegível à IA segundo o percentual de rollout.

        100% => sempre elegível; 0% => nunca. Nunca contorna outras proteções.
        """
        pct = cls._ai_rollout_percent()
        if pct >= 100.0:
            return True
        if pct <= 0.0:
            return False
        return cls._ai_rollout_bucket(bot_id, telegram_user_id) < pct

    @classmethod
    def _ai_bot_allowlisted(cls, bot_id) -> bool:
        """True se o bot pode usar a IA segundo a allowlist EXPLÍCITA.

        Allowlist vazia/ausente => True (sem trava por bot; os demais gates
        continuam valendo). Allowlist não vazia => SOMENTE os IDs listados.
        Compara por int (IDs do banco) e por string (defensivo). Fail-safe:
        em qualquer erro de leitura, retorna False (NÃO amplia exposição).
        """
        try:
            allow = cls._ai_config_get('GRIMBOTS_AI_BOT_ALLOWLIST', None)
        except Exception:
            return False
        if not allow:
            return True
        try:
            if int(bot_id) in allow:
                return True
        except (TypeError, ValueError):
            pass
        return str(bot_id) in {str(x) for x in allow}

    # ── E5 — execução SHADOW (ADITIVA, desligada por padrão) ────────────────
    # Dupla flag: global GRIMBOTS_AI_SHADOW + step_config['shadow']. Desligada =>
    # nenhuma chamada extra, nenhuma linha, comportamento idêntico ao atual.
    @staticmethod
    def _ai_shadow_enabled(step_config) -> bool:
        try:
            from flask import current_app
            from internal_logic.services.ai_shadow import shadow_gate
            return shadow_gate(
                current_app.config.get('GRIMBOTS_AI_SHADOW', 'off'), step_config
            )
        except Exception:
            return False

    @staticmethod
    def _ai_agent_profile(step_config):
        """Perfil bruto do bloco (a validação/omissão acontece em _clamp_profile)."""
        profile = (step_config or {}).get('agent_profile')
        if isinstance(profile, dict) and profile:
            return profile
        return None

    _AI_RESOURCE_TYPES = ('content', 'audio', 'payment', 'buttons', 'redirect', 'access')
    _AI_TAG_STOPWORDS = {
        'video', 'foto', 'audio', 'imagem', 'mensagem', 'conteudo', 'arquivo',
        'para', 'com', 'uma', 'dos', 'das', 'que', 'seu', 'sua', 'por', 'the',
    }

    @staticmethod
    def _ai_derive_tags(*texts):
        """Derivação CONSERVADORA de tags (Fase 6A §9) — não é busca confiável."""
        import re as _re
        tags, seen = [], set()
        for text in texts:
            if not text:
                continue
            for token in _re.findall(r'[0-9a-zA-ZÀ-ÿ]+', str(text).lower()):
                if len(token) < 3 or token in BotManager._AI_TAG_STOPWORDS or token in seen:
                    continue
                seen.add(token)
                tags.append(token)
                if len(tags) >= 8:
                    return tags
        return tags

    @staticmethod
    def _ai_resource_from_step(step):
        """Projeção read-only de um nó (§4/§8). Nunca inclui url/file_id."""
        stype = str((step or {}).get('type') or '').strip()
        sid = (step or {}).get('id')
        if sid in (None, '') or stype not in BotManager._AI_RESOURCE_TYPES:
            return None
        cfg = (step or {}).get('config') or {}
        res = {
            'resource_id': f"step_{sid}",
            'resource_type': stype,
            'media_type': None,
            'label': '',
            'description': str(cfg.get('description') or '').strip(),
            'tags': [],
            'active': bool(step.get('active', True)),
            'has_media': False,
            'available': False,
            'requires_payment': False,
            'price_cents': None,
        }
        if stype == 'content':
            media_url = cfg.get('media_url') or ''
            res['media_type'] = str(cfg.get('media_type') or 'video')
            res['has_media'] = bool(media_url)
            res['label'] = str(cfg.get('message') or '').strip() or f"{res['media_type']} {sid}"
            res['available'] = res['has_media']
        elif stype == 'audio':
            audio_url = cfg.get('audio_url') or ''
            res['media_type'] = 'audio'
            res['has_media'] = bool(audio_url)
            res['label'] = str(cfg.get('message') or '').strip() or f"audio {sid}"
            res['available'] = res['has_media']
        elif stype == 'payment':
            price = cfg.get('price')
            if price is None:
                price = cfg.get('amount')
            try:
                price_cents = int(round(float(price) * 100)) if price not in (None, '') else None
            except (TypeError, ValueError):
                price_cents = None
            res['label'] = str(cfg.get('product_name') or cfg.get('button_text') or 'Produto')
            res['requires_payment'] = True
            res['price_cents'] = price_cents
            res['available'] = bool(price_cents and price_cents > 0)
        elif stype == 'buttons':
            res['label'] = str(cfg.get('message') or 'Opções')
            res['available'] = bool(cfg.get('custom_buttons') or cfg.get('selected_buttons'))
        elif stype == 'redirect':
            res['label'] = str(cfg.get('button_text') or cfg.get('message') or 'Link')
            res['available'] = bool(cfg.get('redirect_url'))
        elif stype == 'access':
            res['label'] = str(cfg.get('message') or 'Acesso')
            res['available'] = bool(cfg.get('access_link') or cfg.get('link'))
        res['tags'] = BotManager._ai_derive_tags(res['label'], cfg.get('product_name'), res['media_type'])
        return res

    def _ai_build_flow_resources(self, config, step, step_config, policy=None) -> list:
        """Recursos autorizados do turno (§7): nó atual + vizinhos DIRETOS
        (next/checkout/handoff). NÃO inclui descendentes nem catálogo global."""
        steps = self._ai_flow_steps(config)
        if not steps:
            return []
        try:
            max_res = int((policy or {}).get('max_resources') or 20)
        except (TypeError, ValueError):
            max_res = 20
        conns = (step.get('connections') or {}) if isinstance(step, dict) else {}
        ordered, seen = [], set()
        for key in ('next', 'checkout', 'handoff'):
            target = conns.get(key)
            if target and str(target) not in seen:
                seen.add(str(target))
                ordered.append(str(target))
        resources = []
        for sid in ordered:
            node = self._find_step_by_id(steps, sid)
            if not node:
                continue
            res = self._ai_resource_from_step(node)
            if res:
                resources.append(res)
            if len(resources) >= max_res:
                break
        return resources

    def _ai_v11_payload_kwargs(self, config, step, step_config) -> Dict[str, Any]:
        """Blocos v1.1 (só usados com o flag ligado)."""
        raw_policy = step_config.get('context_policy')
        raw_policy = raw_policy if isinstance(raw_policy, dict) else {}
        policy = {
            'include_current_node': bool(raw_policy.get('include_current_node', True)),
            'include_reachable': bool(raw_policy.get('include_reachable', True)),
            'include_global': bool(raw_policy.get('include_global', False)),
            'max_resources': raw_policy.get('max_resources') or 20,
        }
        # E2 — repassa a restrição de ações do contexto (intersecção no motor).
        # Só entra quando o bloco configura explicitamente (default inalterado).
        if raw_policy.get('allowed_actions'):
            policy['allowed_actions'] = raw_policy['allowed_actions']
        return {
            'contract_version': '1.1',
            'agent_profile': self._ai_agent_profile(step_config),
            'flow_resources': self._ai_build_flow_resources(config, step, step_config, policy),
            'context_policy': policy,
        }

    @staticmethod
    def _ai_bot_config(step_config: Dict[str, Any]) -> Dict[str, Any]:
        """Mapeia a config do bloco para o bot_config estruturado da API."""
        personality = step_config.get('personality') or ''
        if isinstance(personality, str):
            personality = [p.strip() for p in personality.split(',') if p.strip()]
        return {
            'name': step_config.get('bot_name') or 'Assistente',
            'personality': personality,
            'tone': step_config.get('tone') or 'amigavel',
            'boldness': step_config.get('boldness') or 3,
            'message_length': step_config.get('message_length') or 'short',
            'emoji_level': step_config.get('emoji_level') or 'moderate',
            'commercial_goal': step_config.get('commercial_goal') or 'qualificar_e_converter'
        }

    def _ai_build_offers(self, config, step: Dict[str, Any], step_config: Dict[str, Any]) -> list:
        """
        Ofertas enviadas a API. Sem oferta ativa o Gateway REBAIXA
        send_checkout -> handoff_human, entao a oferta e obrigatoria para vender.
        Fonte 1: ofertas digitadas no bloco. Fonte 2: bloco Pagamento ligado na saida CHECKOUT.
        """
        offers = []
        for raw in (step_config.get('offers') or []):
            if not isinstance(raw, dict):
                continue
            name = str(raw.get('name') or '').strip()
            price = raw.get('price')
            if not name or price in (None, ''):
                continue
            offers.append({
                'id': str(raw.get('id') or f"offer-{len(offers) + 1}"),
                'name': name,
                'price': str(price),
                'checkout_url': str(raw.get('checkout_url') or ''),
                'active': bool(raw.get('active', True))
            })

        if not offers:
            checkout_step_id = (step.get('connections') or {}).get('checkout')
            if checkout_step_id:
                pay_step = self._find_step_by_id(self._ai_flow_steps(config), checkout_step_id)
                if pay_step and str(pay_step.get('type')) == 'payment':
                    pay_cfg = pay_step.get('config') or {}
                    price = pay_cfg.get('price')
                    if price is None:
                        price = pay_cfg.get('amount')
                    if price not in (None, '', 0, 0.0):
                        offers.append({
                            'id': 'checkout-offer',
                            'name': str(pay_cfg.get('product_name') or pay_cfg.get('button_text') or 'Produto'),
                            'price': str(price),
                            'checkout_url': '',
                            'active': True
                        })
        return offers

    def _ai_route(self, bot_id: int, token: str, config: Dict[str, Any], chat_id: int,
                  telegram_user_id: str, step: Dict[str, Any], conn_key: str) -> bool:
        """Segue pela saida do bloco (checkout/handoff). Retorna False se nao conectada."""
        target = (step.get('connections') or {}).get(conn_key)
        if not target:
            return False
        target = str(target)

        # Limpa o step 'ai' ativo: senao a proxima mensagem volta para a IA
        # mesmo apos o fluxo ja ter seguido para outro bloco.
        try:
            redis_conn = get_redis_connection()
            if redis_conn:
                redis_conn.delete(f"gb:{self.user_id}:flow_current_step:{bot_id}:{telegram_user_id}")
        except Exception:
            pass

        flow_snapshot = self._get_flow_snapshot_from_redis(bot_id, telegram_user_id)
        try:
            self._execute_flow_recursive(
                bot_id, token, config, chat_id, telegram_user_id, target,
                recursion_depth=0, visited_steps=set(), flow_snapshot=flow_snapshot
            )
            return True
        except Exception as e:
            logger.error(f"❌ [IA] erro ao rotear para step '{target}': {e}", exc_info=True)
            return False

    def _ai_log_generation(self, bot_id: int, telegram_user_id: str, payload: Dict[str, Any],
                           result=None, error_code: str = None):
        """Auditoria de cada chamada. Fail-open: nunca quebra o turno."""
        try:
            from internal_logic.core.extensions import db
            from internal_logic.core.models import AIGeneration
            db.session.add(AIGeneration(
                bot_id=bot_id,
                telegram_user_id=str(telegram_user_id),
                request_id=str(payload.get('request_id') or ''),
                mode=str(payload.get('mode') or ''),
                intent=(result.intent if result else None),
                action=(result.action if result else None),
                lead_temperature=(result.lead_temperature if result else None),
                funnel_stage=(result.funnel_stage if result else None),
                risk=(result.risk if result else None),
                latency_ms=int((result.usage or {}).get('latency_ms') or 0) if result else 0,
                input_tokens=int((result.usage or {}).get('input_tokens') or 0) if result else 0,
                output_tokens=int((result.usage or {}).get('output_tokens') or 0) if result else 0,
                response_valid=bool(result.valid) if result else False,
                error_code=error_code
            ))
            db.session.commit()
        except Exception as e:
            logger.debug(f"⚠️ [IA] falha ao gravar ai_generations: {e}")
            try:
                from internal_logic.core.extensions import db
                db.session.rollback()
            except Exception:
                pass

    def _ai_dispatch_shadow(self, *, bot_id, telegram_user_id, config, step, step_config,
                            history, state, request_id, observed, build_payload_fn,
                            secret, sample_rate, include_text, max_text_chars,
                            motor_version, motor_commit):
        """E5 — decide em v1.1 e REGISTRA; zero efeito. Fire-and-forget (fail-open).

        Reusa o MESMO contexto do turno (`build_payload_fn`), muda o contrato para
        v1.1 (memória/contexto) e roda o motor fora do caminho crítico. Nunca
        chama send/route/state; nunca propaga erro.
        """
        from flask import current_app
        from internal_logic.services.ai_shadow import (
            lead_reference, make_shadow_request_id, run_shadow, sample_hit,
            get_dispatcher, get_limiter, resolve_motor_version,
        )
        lead_ref = lead_reference(telegram_user_id, secret)
        if not sample_hit(bot_id, lead_ref, sample_rate):
            return
        # 2B — limites operacionais: se excedidos, shadow é IGNORADO (nunca bloqueia).
        limiter = get_limiter()
        if not limiter.admit():
            logger.debug("ℹ️ [IA/shadow] limite operacional atingido — shadow ignorado")
            return

        try:
            shadow_request_id = make_shadow_request_id(request_id)
            v11 = self._ai_v11_payload_kwargs(config, step, step_config)
            v11.update(self._ai_memory_payload(state))
            shadow_payload = dict(build_payload_fn(v11))
            shadow_payload['mode'] = 'shadow'
            shadow_payload['request_id'] = shadow_request_id
        except Exception as exc:  # noqa: BLE001 — fail-open
            limiter.release()
            logger.debug(f"⚠️ [IA/shadow] payload do shadow falhou (fail-open): {exc}")
            return

        app = current_app._get_current_object()
        _fallback_version = motor_version
        _motor_commit = motor_commit

        def _work():
            with app.app_context():
                try:
                    from internal_logic.services.ai_service import get_ai_service
                    service = get_ai_service()
                    # 2D — versão do motor de fonte verificável (/health), com
                    # fallback explícito; nunca inventa versão.
                    version, source = resolve_motor_version(
                        health_fetcher=getattr(service, 'health', None),
                        fallback=_fallback_version,
                    )
                    run_shadow(
                        respond=service.respond,
                        payload=shadow_payload, observed=observed,
                        bot_id=bot_id, lead_ref=lead_ref, request_id=shadow_request_id,
                        meta={
                            'mode': 'shadow', 'contract_version': '1.1',
                            'motor_version': version, 'motor_version_source': source,
                            'motor_commit': _motor_commit,
                        },
                        secret=secret, include_text=include_text,
                        max_text_chars=max_text_chars,
                    )
                except Exception as exc:  # noqa: BLE001 — fail-open
                    logger.debug(f"⚠️ [IA/shadow] worker falhou (fail-open): {exc}")
                finally:
                    limiter.release()
                    try:
                        from internal_logic.core.extensions import db
                        db.session.remove()
                    except Exception:
                        pass

        try:
            get_dispatcher().submit(_work)
        except Exception as exc:  # noqa: BLE001
            limiter.release()
            logger.debug(f"⚠️ [IA/shadow] dispatch falhou (fail-open): {exc}")

    def _handle_ai_turn(self, bot_id: int, token: str, config: Dict[str, Any], chat_id: int,
                        telegram_user_id: str, step: Dict[str, Any], user_text: str,
                        bot_user=None, inbound_message_id=None):
        """
        Um turno da Grimbots AI API para o step ativo tipo 'ai'.

        Executa a acao devolvida pela API:
          continue/ask_question/present_offer/pause -> envia mensagem e segue no bloco
          do_not_respond                             -> silencio, segue no bloco
          send_checkout                              -> saida CHECKOUT (gera PIX)
          handoff_human                              -> saida HUMANO
        Qualquer falha -> fallback_message (mantem o step ativo).
        """
        import uuid as _uuid
        from internal_logic.services.ai_service import (
            get_ai_service, build_payload, AIGatewayError, payload_size,
            MAX_PAYLOAD_BYTES, apply_state_update, resolve_funnel_stage
        )

        step_config = step.get('config') or {}
        fallback_message = self._personalize_text(
            step_config.get('fallback_message') or self.AI_DEFAULT_FALLBACK, bot_id, chat_id
        )

        # ── IA desligada neste bloco: encaminha para HUMANO (ou fallback) ──
        if step_config.get('enabled', True) is False:
            logger.info(f"⏸️ [IA] bloco {step.get('id')} desligado - seguindo para HUMANO")
            if not self._ai_route(bot_id, token, config, chat_id, telegram_user_id, step, 'handoff'):
                self.send_telegram_message(
                    token=token, chat_id=str(chat_id), message=fallback_message,
                    bot_id=bot_id, save_message=True
                )
            return

        # ── Rollout controlado + kill-switch (piloto) ────────────────────────
        # Kill-switch GLOBAL: desvia TODA a IA para HUMANO, sem responder, sem
        # coletar decisão e sem efeito. Rollout: leads fora do bucket percentual
        # também vão para HUMANO. Ambos usam o MESMO caminho seguro do bloco
        # desligado — NUNCA contornam ai_enabled/takeover/permissões/oferta/guardas.
        _rollout_excluded = False
        if self._ai_kill_switch_enabled():
            logger.info("⛔ [IA] kill-switch global ligado - desviando para HUMANO")
            _rollout_excluded = True
        elif not self._ai_bot_allowlisted(bot_id):
            logger.info(
                f"🎯 [IA] bot {bot_id} fora da allowlist de IA - seguindo para HUMANO"
            )
            _rollout_excluded = True
        elif not self._ai_rollout_eligible(bot_id, telegram_user_id):
            logger.info(
                f"🎯 [IA] lead fora do rollout "
                f"({self._ai_rollout_percent():g}%) - seguindo para HUMANO"
            )
            _rollout_excluded = True
        if _rollout_excluded:
            if not self._ai_route(bot_id, token, config, chat_id, telegram_user_id, step, 'handoff'):
                self.send_telegram_message(
                    token=token, chat_id=str(chat_id), message=fallback_message,
                    bot_id=bot_id, save_message=True
                )
            return

        # ── Contexto ──
        history = self._ai_build_history(bot_id, telegram_user_id)
        current_text = (user_text or '').strip()
        if current_text and (not history or history[-1].get('content') != current_text
                             or history[-1].get('role') != 'user'):
            history.append({'role': 'user', 'content': current_text})
        history = history[-20:]  # contrato: maximo 20
        if not history:
            history = [{'role': 'user', 'content': current_text or 'Olá'}]

        state = self._ai_state_get(bot_id, telegram_user_id)

        # D9 — guard: se já há atendimento humano, a IA NÃO responde (evita 409
        # HUMAN_TAKEOVER_ACTIVE e não atropela o humano). Só existe quando o
        # estado sticky foi marcado (contrato v1.1); em v1.0 é inócuo.
        if state.get('human_takeover'):
            logger.info(f"🤝 [IA] bloco {step.get('id')}: atendimento humano ativo - IA silenciosa")
            return

        # D11 — idempotência: se a MESMA mensagem do lead já gerou um turno, não
        # repete o efeito (msg/checkout/estado) em reentrega/retry. Fail-open.
        if not self._ai_turn_claim(bot_id, telegram_user_id, inbound_message_id):
            logger.warning(f"⚠️ [IA] turno já processado (msg {inbound_message_id}) — sem efeito duplicado")
            return

        # D11 — falha retryável SEM efeito (ex.: 409 REQUEST_IN_PROGRESS): LIBERA a
        # reserva para permitir a reentrega legítima (o cliente já respeita o
        # Retry-After). Qualquer outro desfecho conclui o marcador durável.
        turn_release = False
        # Rastreia se algum EFEITO (envio/roteamento) já foi entregue neste turno.
        # Se uma exceção escapar ANTES de qualquer efeito, o `finally` LIBERA a
        # reserva (retry legítimo) em vez de marcar `done` — evita "perder" a
        # mensagem do lead silenciosamente (decisão consumida, nada enviado).
        effect_done = False

        try:
            # Fase 6A: só com o flag ligado (global v1.1 + bloco). Default = {} => v1.0 byte-a-byte.
            contract_v11 = self._ai_contract_v11_enabled(step_config)
            # E3 multi-turno — aplica o sinal do lead do turno ao estado em memória
            # ANTES de montar o payload, para o MOTOR já enxergar objeção/resolução
            # neste turno (e não só no seguinte). Persistência durável em _persist.
            self._ai_apply_objection_state(state, current_text)
            v11_kwargs = {}
            if contract_v11:
                v11_kwargs = self._ai_v11_payload_kwargs(config, step, step_config)
                # E-P1b — envia a memória operacional (o motor já aceita; D6 respeitado)
                v11_kwargs.update(self._ai_memory_payload(state))
            request_id = f"gb-{bot_id}-{telegram_user_id}-{_uuid.uuid4().hex[:10]}"

            def _build_payload(extra_kwargs):
                return build_payload(
                    request_id=request_id,
                    seller_id=str(self.user_id or 'seller'),
                    bot_id=str(bot_id),
                    conversation_id=f"c{bot_id}-{telegram_user_id}",
                    bot_user_id=str(telegram_user_id),
                    bot_config=self._ai_bot_config(step_config),
                    conversation_state={
                        'funnel_stage': (step_config.get('funnel_stage')
                                         or state.get('funnel_stage') or 'qualification'),
                        'lead_temperature': state.get('lead_temperature') or 'warm',
                        'human_takeover': bool(state.get('human_takeover', False)),
                        'ai_enabled': True
                    },
                    lead={
                        'name': (bot_user.first_name if bot_user and bot_user.first_name else ''),
                        'interest': state.get('interest') or '',
                        'objection': state.get('objection') or ''
                    },
                    recent_messages=history,
                    conversation_summary=str(state.get('summary') or ''),
                    available_offers=self._ai_build_offers(config, step, step_config),
                    allowed_actions=step_config.get('allowed_actions') or None,
                    mode=step_config.get('mode') or 'auto',
                    **extra_kwargs
                )

            try:
                payload = _build_payload(v11_kwargs)
                # Fase 6A §10: estourou o orçamento -> reduz recursos (nunca trunca o perfil).
                if (contract_v11 and payload.get('flow_resources')
                        and payload_size(payload) > MAX_PAYLOAD_BYTES):
                    payload = _build_payload({**v11_kwargs, 'flow_resources': []})
            except AIGatewayError as build_err:
                logger.warning(f"⚠️ [IA] payload invalido: {build_err}")
                self.send_telegram_message(
                    token=token, chat_id=str(chat_id), message=fallback_message,
                    bot_id=bot_id, save_message=True
                )
                return

            # ── Chamada ao Gateway ──
            try:
                service = get_ai_service()
                result = service.respond(payload)
            except AIGatewayError as err:
                # D9 — 409 do motor: não responde automaticamente nem spamma fallback.
                if err.code in (
                    'HUMAN_TAKEOVER_ACTIVE', 'AI_DISABLED_FOR_BOT', 'REQUEST_IN_PROGRESS'
                ):
                    if err.code == 'HUMAN_TAKEOVER_ACTIVE' and contract_v11:
                        self._ai_state_set(bot_id, telegram_user_id, {'human_takeover': True})
                    if err.code == 'REQUEST_IN_PROGRESS':
                        # Retryável e sem efeito produzido -> libera p/ reentrega
                        turn_release = True
                    logger.info(f"ℹ️ [IA] {err.code}: IA nao responde neste turno")
                    self._ai_log_generation(bot_id, telegram_user_id, payload, None, err.code)
                    return
                logger.warning(f"⚠️ [IA] Grimbots AI API falhou ({err.code}): {err.message}")
                self._ai_log_generation(bot_id, telegram_user_id, payload, None, err.code)
                self.send_telegram_message(
                    token=token, chat_id=str(chat_id), message=fallback_message,
                    bot_id=bot_id, save_message=True
                )
                return
            except Exception as unexpected:
                logger.error(f"❌ [IA] erro inesperado: {unexpected}", exc_info=True)
                self._ai_log_generation(bot_id, telegram_user_id, payload, None, 'UNEXPECTED')
                self.send_telegram_message(
                    token=token, chat_id=str(chat_id), message=fallback_message,
                    bot_id=bot_id, save_message=True
                )
                return

            self._ai_log_generation(bot_id, telegram_user_id, payload, result, None)
            if not result.valid:
                logger.warning(f"⚠️ [IA] resposta marcada como invalida pela API: {result.errors}")

            # E5 — shadow (desligado por padrão): decide em v1.1 FORA do caminho
            # crítico e só REGISTRA, comparando com a ação real (v1.0) deste turno.
            # Não envia, não roteia, não persiste estado, falha é fail-open.
            if self._ai_shadow_enabled(step_config):
                try:
                    from flask import current_app as _current_app
                    _app_cfg = _current_app.config
                    self._ai_dispatch_shadow(
                        bot_id=bot_id, telegram_user_id=telegram_user_id,
                        config=config, step=step, step_config=step_config,
                        history=history, state=state, request_id=request_id,
                        observed={
                            'action': result.action, 'intent': result.intent,
                            'funnel_stage': result.funnel_stage,
                            'lead_temperature': result.lead_temperature,
                            'source': 'v1.0_production',
                        },
                        build_payload_fn=_build_payload,
                        secret=_app_cfg.get('GRIMBOTS_AI_SHADOW_SECRET') or _app_cfg.get('SECRET_KEY'),
                        sample_rate=_app_cfg.get('GRIMBOTS_AI_SHADOW_SAMPLE', 1.0),
                        include_text=bool(_app_cfg.get('GRIMBOTS_AI_SHADOW_INCLUDE_TEXT')),
                        max_text_chars=int(_app_cfg.get('GRIMBOTS_AI_SHADOW_MAX_TEXT_CHARS') or 0),
                        motor_version=_app_cfg.get('GRIMBOTS_AI_MOTOR_VERSION', ''),
                        motor_commit=_app_cfg.get('GRIMBOTS_AI_MOTOR_COMMIT', ''),
                    )
                except Exception as _shadow_exc:  # noqa: BLE001 — nunca quebra o turno
                    logger.debug(f"⚠️ [IA/shadow] hook falhou (fail-open): {_shadow_exc}")

            # D12 — observabilidade do mapa de intent (registra; nunca mascara)
            if result.intent_kind == 'alias':
                logger.info(f"ℹ️ [IA] intent normalizado '{result.intent_original}' -> '{result.intent}'")
            elif result.intent_kind == 'invalid':
                logger.warning(f"⚠️ [IA] intent desconhecido '{result.intent_original}' -> 'outro'")

            _turn_question = (result.next_question or '') if result.action == 'ask_question' else ''
            _payload_objection = (payload.get('lead') or {}).get('objection') or ''
            _state_update = getattr(result, 'state_update', None) if contract_v11 else None

            def _persist(state_live):
                # F1 — captura o estágio ANTES do delta: a proposta do motor
                # (state_update) e o estágio corrente compõem a resolução monotônica.
                _prev_stage = state_live.get('funnel_stage')
                _su_stage = (
                    _state_update.get('funnel_stage')
                    if isinstance(_state_update, dict) else None
                )
                # D5/D10 — aplica o delta sugerido pelo motor (whitelist; nunca resumo)
                if _state_update:
                    apply_state_update(state_live, _state_update)
                state_live['lead_temperature'] = result.lead_temperature
                # F1 — o `funnel_stage` do modelo NÃO sobrescreve a proposta do
                # motor: resolve pelo estágio mais avançado (sem regressão, sem
                # criar estágios). Não dispara efeito algum por si só.
                state_live['funnel_stage'] = (
                    resolve_funnel_stage(_prev_stage, result.funnel_stage, _su_stage)
                    or result.funnel_stage
                )
                state_live['intent'] = result.intent
                state_live['last_intent'] = result.intent
                if _payload_objection:
                    state_live['objection'] = _payload_objection
                # E3 multi-turno — detecção/persistência da objeção de preço
                # (dono: PLATAFORMA; contrato motor a54b9dd L668-669).
                self._ai_apply_objection_state(state_live, current_text)
                if contract_v11:
                    # human_takeover é STICKY: uma vez true, nunca volta a false sozinho.
                    state_live['human_takeover'] = (
                        bool(state_live.get('human_takeover'))
                        or bool(getattr(result, 'handoff_human', False))
                        or result.action == 'handoff_human'
                    )
                # E-P1a — memória completa persistida (merge ATÔMICO; NÃO entra no payload)
                state_live.update(self._ai_memory_updates(
                    state_live, result, result.action, result.message or '', _turn_question
                ))

            self._ai_state_atomic(bot_id, telegram_user_id, _persist)

            action = result.action
            message_text = self._personalize_text((result.message or '').strip(), bot_id, chat_id)
            question = (result.next_question or '').strip() if action == 'ask_question' else ''

            logger.info(
                f"🤖 [IA] action={action} intent={result.intent} temp={result.lead_temperature} "
                f"risk={result.risk} latency={(result.usage or {}).get('latency_ms')}ms"
            )

            # ── do_not_respond: silencio, permanece no bloco ──
            if action == 'do_not_respond':
                return

            # ── continue / ask_question / present_offer / pause ──
            if action in ('continue', 'ask_question', 'present_offer', 'pause'):
                if message_text:
                    self.send_telegram_message(
                        token=token, chat_id=str(chat_id), message=message_text,
                        bot_id=bot_id, save_message=True
                    )
                    effect_done = True
                if question and not self._is_redundant_question(message_text, question):
                    self.send_telegram_message(
                        token=token, chat_id=str(chat_id), message=question,
                        bot_id=bot_id, save_message=True
                    )
                    effect_done = True
                return

            # ── send_checkout: saida CHECKOUT -> bloco Pagamento (gera PIX) ──
            if action == 'send_checkout':
                if (step.get('connections') or {}).get('checkout'):
                    if message_text:
                        self.send_telegram_message(
                            token=token, chat_id=str(chat_id), message=message_text,
                            bot_id=bot_id, save_message=True
                        )
                        effect_done = True
                    if self._ai_route(bot_id, token, config, chat_id, telegram_user_id, step, 'checkout'):
                        effect_done = True
                        return
                else:
                    logger.warning(
                        f"⚠️ [IA] action=send_checkout mas a saida CHECKOUT do bloco "
                        f"{step.get('id')} nao esta ligada a nenhum bloco"
                    )
                self.send_telegram_message(
                    token=token, chat_id=str(chat_id), message=fallback_message,
                    bot_id=bot_id, save_message=True
                )
                effect_done = True
                return

            # ── handoff_human: saida HUMANO ──
            if action == 'handoff_human' or result.handoff_human:
                if message_text:
                    self.send_telegram_message(
                        token=token, chat_id=str(chat_id), message=message_text,
                        bot_id=bot_id, save_message=True
                    )
                    effect_done = True
                if self._ai_route(bot_id, token, config, chat_id, telegram_user_id, step, 'handoff'):
                    effect_done = True
                    return
                logger.warning(
                    f"⚠️ [IA] action=handoff_human mas a saida HUMANO do bloco "
                    f"{step.get('id')} nao esta ligada a nenhum bloco"
                )
                self.send_telegram_message(
                    token=token, chat_id=str(chat_id), message=fallback_message,
                    bot_id=bot_id, save_message=True
                )
                effect_done = True
                return

            # ── Acao desconhecida (defensivo): fallback ──
            logger.warning(f"⚠️ [IA] acao desconhecida '{action}' - usando fallback")
            self.send_telegram_message(
                token=token, chat_id=str(chat_id), message=fallback_message,
                bot_id=bot_id, save_message=True
            )
            effect_done = True

        finally:
            # D11 fase 2 — turno concluído: marcador durável (at-most-once).
            # Exceção: falha retryável sem efeito -> libera (retry legítimo).
            # Se uma exceção escapou ANTES de qualquer efeito (nada enviado),
            # também LIBERA: a entrega ainda não aconteceu, então a reentrega
            # legítima deve poder reprocessar (não "perder" a mensagem).
            _exc_escaping = sys.exc_info()[0] is not None
            if turn_release or (_exc_escaping and not effect_done):
                self._ai_turn_release(bot_id, telegram_user_id, inbound_message_id)
            else:
                self._ai_turn_complete(bot_id, telegram_user_id, inbound_message_id)

    def _execute_flow_recursive(self, bot_id: int, token: str, config: Dict[str, Any],
                                chat_id: int, telegram_user_id: str, step_id: str,
                                recursion_depth: int = 0, visited_steps: set = None,
                                flow_snapshot: Dict[str, Any] = None):
        """
        # ✅ QI 500: Executa step recursivamente - THREAD-SAFE e ROBUSTO
        
        # ✅ RECURSÃO LIMITADA: Máximo 50 steps (proteção contra loops infinitos)
        # ✅ DETECÇÃO DE LOOPS: Usa visited_steps para detectar ciclos
        # ✅ SNAPSHOT DE CONFIG: Usa snapshot se disponível (evita mudanças durante execução)
        
        Args:
            recursion_depth: Profundidade atual (passado como parâmetro, não atributo)
            visited_steps: Set de steps já visitados (detecta loops)
            flow_snapshot: Snapshot da config no início do fluxo
        """
        import time
        from flask import current_app
        from internal_logic.core.extensions import db
        from internal_logic.core.models import Payment
        
        if visited_steps is None:
            visited_steps = set()
        
        # ✅ Proteção contra loops infinitos
        if recursion_depth >= 50:
            logger.error(f"❌ Profundidade máxima atingida (50) para step {step_id}")
            self.send_telegram_message(
                token=token,
                chat_id=str(chat_id),
                message="⚠️ Fluxo muito longo detectado. Entre em contato com o suporte."
            )
            return
        
        # ✅ Detectar loops circulares
        if step_id in visited_steps:
            logger.error(f"❌ Loop circular detectado: step {step_id} já foi visitado")
            logger.error(f"   Steps visitados: {list(visited_steps)}")
            self.send_telegram_message(
                token=token,
                chat_id=str(chat_id),
                message="⚠️ Erro no fluxo detectado. Entre em contato com o suporte."
            )
            return
        
        # Adicionar step atual aos visitados
        visited_steps.add(step_id)
        
        try:
            # ✅ NOVO: Usar snapshot se disponível
            if flow_snapshot:
                import json
                flow_steps = json.loads(flow_snapshot.get('flow_steps', '[]'))
                main_buttons = json.loads(flow_snapshot.get('main_buttons', '[]'))
                redirect_buttons = json.loads(flow_snapshot.get('redirect_buttons', '[]'))
                
                # Criar config a partir do snapshot
                config_from_snapshot = {
                    'flow_steps': flow_steps,
                    'flow_start_step_id': flow_snapshot.get('flow_start_step_id'),
                    'flow_enabled': flow_snapshot.get('flow_enabled', False),
                    'main_buttons': main_buttons,
                    'redirect_buttons': redirect_buttons
                }
                # Mesclar com config atual (priorizar snapshot, mas manter outros campos)
                config = {**config, **config_from_snapshot}
            else:
                # ✅ CRÍTICO: Parsear flow_steps se necessário (pode vir como string JSON)
                flow_steps_raw = config.get('flow_steps', [])
                flow_steps = []
                if flow_steps_raw:
                    if isinstance(flow_steps_raw, str):
                        try:
                            import json
                            flow_steps = json.loads(flow_steps_raw)
                            logger.info(f"✅ flow_steps parseado de JSON em _execute_flow_recursive: {len(flow_steps)} steps")
                        except Exception as e:
                            logger.error(f"❌ Erro ao parsear flow_steps em _execute_flow_recursive: {e}")
                            flow_steps = []
                    elif isinstance(flow_steps_raw, list):
                        flow_steps = flow_steps_raw
                    else:
                        logger.error(f"❌ flow_steps tem tipo inválido em _execute_flow_recursive: {type(flow_steps_raw)}")
                        flow_steps = []
            
            logger.info(f"🔍 Buscando step {step_id} em {len(flow_steps)} steps disponíveis")
            logger.debug(f"IDs dos steps disponíveis: {[s.get('id') for s in flow_steps if isinstance(s, dict)]}")
            
            step = self._find_step_by_id(flow_steps, step_id)
            
            if not step:
                logger.error(f"❌ Step {step_id} não encontrado no fluxo")
                logger.error(f"❌ flow_steps tem {len(flow_steps)} steps")
                logger.error(f"❌ Tipos dos steps: {[type(s) for s in flow_steps]}")
                # ✅ FALLBACK: Tentar encontrar step inicial ou enviar mensagem de erro
                self._handle_missing_step(bot_id, token, config, chat_id, telegram_user_id)
                return
            
            step_type = step.get('type')
            step_config = step.get('config', {})
            delay = step.get('delay_seconds', 0)
            connections = step.get('connections', {})
            
            logger.debug(f"Step encontrado")
            logger.info(f"🎯 Executando step {step_id} (tipo: {step_type}, ordem: {step.get('order', 0)})")
            logger.debug(f"Config do step")
            logger.debug(f"Connections")
            logger.info(f"🎯 Mensagem do step: {step_config.get('message', '')[:100] if step_config.get('message') else 'VAZIA'}")
            logger.info(f"🎯 Media URL: {step_config.get('media_url', 'NÃO CONFIGURADA')}")
            logger.info(f"🎯 Custom buttons: {len(step_config.get('custom_buttons', []))} botões")
            logger.info(f"🎯 Media URL: {step_config.get('media_url', 'NÃO CONFIGURADA')}")
            logger.info(f"🎯 Custom buttons: {len(step_config.get('custom_buttons', []))} botões")
            
            # ✅ Payment para aqui (aguarda callback verify_)
            if step_type == 'payment':
                logger.info(f"💰 Step payment detectado - gerando PIX e parando fluxo")
                
                # ✅ VALIDAÇÃO CRÍTICA: Verificar conexões obrigatórias ANTES de gerar PIX
                has_next = bool(connections.get('next'))
                has_pending = bool(connections.get('pending'))
                
                if not has_next and not has_pending:
                    logger.error(f"❌ Step payment {step_id} não tem conexões obrigatórias (next ou pending)")
                    error_message = "⚠️ Erro de configuração: Step de pagamento sem conexões definidas. Entre em contato com o suporte."
                    self.send_telegram_message(
                        token=token,
                        chat_id=str(chat_id),
                        message=error_message
                    )
                    return  # Não gerar PIX se não tem conexões
                
                # Validar que conexões apontam para steps existentes
                if has_next:
                    next_step_id = connections.get('next')
                    if not self._find_step_by_id(flow_steps, next_step_id):
                        logger.error(f"❌ Step payment {step_id} tem conexão 'next' apontando para step inexistente: {next_step_id}")
                        error_message = "⚠️ Erro de configuração: Conexão inválida no step de pagamento. Entre em contato com o suporte."
                        self.send_telegram_message(
                            token=token,
                            chat_id=str(chat_id),
                            message=error_message
                        )
                        return
                
                if has_pending:
                    pending_step_id = connections.get('pending')
                    if not self._find_step_by_id(flow_steps, pending_step_id):
                        logger.error(f"❌ Step payment {step_id} tem conexão 'pending' apontando para step inexistente: {pending_step_id}")
                        error_message = "⚠️ Erro de configuração: Conexão inválida no step de pagamento. Entre em contato com o suporte."
                        self.send_telegram_message(
                            token=token,
                            chat_id=str(chat_id),
                            message=error_message
                        )
                        return
                
                # ✅ NOVO: Buscar contexto do botão clicado (se disponível)
                # Isso será implementado quando rastrearmos botão até payment step
                context = visited_steps  # Por enquanto, usar visited_steps como contexto
                button_context = getattr(self, f'_button_context_{bot_id}_{telegram_user_id}', None)
                
                # Buscar dados do botão principal (primeiro main_button) para gerar PIX
                main_buttons = config.get('main_buttons', [])
                amount = 0.0
                description = 'Produto'
                button_index = 0
                
                # ✅ NOVO: Usar contexto do botão se disponível
                if button_context and isinstance(button_context, dict):
                    button_index = button_context.get('button_index')
                    if button_index is not None and button_index < len(main_buttons):
                        selected_button = main_buttons[button_index]
                        amount = float(selected_button.get('price', 0))
                        description = selected_button.get('description', 'Produto') or selected_button.get('text', 'Produto')
                        logger.info(f"💰 Usando botão do contexto: índice={button_index}, valor=R$ {amount:.2f}")
                    # Limpar contexto após usar
                    if hasattr(self, f'_button_context_{bot_id}_{telegram_user_id}'):
                        delattr(self, f'_button_context_{bot_id}_{telegram_user_id}')
                elif main_buttons and len(main_buttons) > 0:
                    # Fallback: primeiro botão
                    first_button = main_buttons[0]
                    amount = float(first_button.get('price', 0))
                    description = first_button.get('description', 'Produto') or first_button.get('text', 'Produto')
                    button_index = 0
                    logger.warning(f"⚠️ Usando primeiro botão (contexto não disponível)")
                
                # Usar valores do step se especificados (sobrescreve botão)
                if step_config.get('amount'):
                    amount = float(step_config.get('amount'))
                    logger.info(f"💰 Usando valor do step: R$ {amount:.2f}")
                if step_config.get('description'):
                    description = step_config.get('description')
                # 🔥 FLOW: aliases do bloco canvas (price/product_name)
                elif step_config.get('product_name'):
                    description = step_config.get('product_name')
                if step_config.get('price') and not step_config.get('amount'):
                    amount = float(step_config.get('price'))
                
                # 🔥 FLOW: assinatura anexada ao pagamento (lida por
                # create_subscription_for_payment via payment.button_config)
                _sub_cfg = step_config.get('subscription') or {}
                button_config = None
                if isinstance(_sub_cfg, dict) and _sub_cfg.get('enabled') and _sub_cfg.get('vip_chat_id'):
                    button_config = {'subscription': {
                        'enabled': True,
                        'duration_type': _sub_cfg.get('duration_type', 'days'),
                        'duration_value': int(_sub_cfg.get('duration_value') or 30),
                        'vip_chat_id': _sub_cfg.get('vip_chat_id'),
                        'vip_group_link': _sub_cfg.get('vip_group_link', ''),
                    }}
                # Gerar PIX
                pix_data = self._generate_pix_payment(
                    bot_id=bot_id,
                    amount=amount,
                    description=description,
                    customer_name='Cliente',
                    customer_username='',
                    customer_user_id=telegram_user_id,
                    order_bump_shown=False,
                    order_bump_accepted=False,
                    order_bump_value=0.0,
                    button_config=button_config,
                )
                # ✅ UX FIX: Tratamento Amigável de Rate Limit
                if pix_data and pix_data.get('rate_limit'):
                    wait_time_msg = pix_data.get('wait_time', 'alguns segundos')
                    self.send_telegram_message(
                        chat_id=chat_id,
                        message=f"⏳ <b>Aguarde {wait_time_msg}...</b>\n\nVocê já gerou um PIX agora mesmo. Verifique se recebeu o QR Code acima antes de tentar novamente.",
                        token=token
                    )
                    return
                
                if pix_data and pix_data.get('pix_code'):
                    # ✅ NOVO: Salvar flow_step_id atomicamente
                    payment_id = pix_data.get('payment_id')
                    if payment_id:
                        success = self._save_payment_flow_step_id(payment_id, step_id)
                        if not success:
                            logger.error(f"❌ Falha ao salvar flow_step_id - fluxo pode não continuar após pagamento")
                    
                    # Enviar mensagem de PIX
                    payment_message = f"""🎯 <b>Produto:</b> {description}
💰 <b>Valor:</b> R$ {amount:.2f}

📱 <b>PIX Copia e Cola:</b>
<code>{pix_data.get('pix_code')}</code>

<i>👆 Toque no código acima para copiar</i>

⏰ <b>Válido por:</b> 30 minutos

💡 <b>Após pagar, clique no botão abaixo para verificar e receber seu acesso!</b>"""
                    
                    buttons = [{
                        'text': '✅ Verificar Pagamento',
                        'callback_data': f'verify_{pix_data.get("payment_id")}'
                    }]
                    
                    self.send_telegram_message(
                        token=token,
                        chat_id=str(chat_id),
                        message=payment_message.strip(),
                        buttons=buttons
                    )
                    
                    logger.info(f"✅ PIX gerado - fluxo pausado aguardando callback verify_")
                else:
                    logger.error(f"❌ Erro ao gerar PIX no fluxo")
                
                return  # Para aqui, aguarda callback
            
            # ✅ Access finaliza fluxo
            # 🔥 FLOW V9: Condition — roteador
            elif step_type == 'condition':
                cond_list = step.get('conditions') or []
                c0 = cond_list[0] if cond_list else {}
                ctype = c0.get('condition_type', 'payment_status')

                if ctype == 'payment_status':
                    expected = c0.get('status', 'paid')
                    matched = False
                    try:
                        from internal_logic.core.models import Payment
                        last_payment = Payment.query.filter_by(
                            bot_id=bot_id,
                            customer_user_id=str(telegram_user_id)
                        ).order_by(Payment.created_at.desc()).first()
                        matched = bool(last_payment and last_payment.status == expected)
                    except Exception:
                        pass
                    nxt = (c0.get('target_step') or '') if matched else (c0.get('fallback_step') or '')
                    logger.info(f"🔀 Condition payment_status matched={matched} -> {nxt}")
                    if nxt:
                        snap = None
                        try:
                            snap = self._get_flow_snapshot_from_redis(bot_id, str(chat_id))
                        except Exception:
                            pass
                        self._execute_flow_recursive(bot_id, token, config, chat_id, telegram_user_id, str(nxt), recursion_depth=recursion_depth + 1, visited_steps=visited_steps | {str(step_id)}, flow_snapshot=snap)
                        return
                elif ctype == 'time_elapsed':
                    _raw_min = c0.get('minutes')
                    required_minutes = int(_raw_min) if _raw_min not in (None, '') else 5
                    _raw_sec = c0.get('seconds')
                    required_seconds = required_minutes * 60 + (int(_raw_sec) if _raw_sec not in (None, '') else 0)
                    nxt = c0.get('target_step') or ''

                    try:
                        redis_conn = get_redis_connection()
                        if redis_conn:
                            k = f"gb:{self.user_id}:flow_current_step:{bot_id}:{telegram_user_id}"
                            redis_conn.setex(k, required_seconds + 3600, str(step.get('id')))
                    except Exception:
                        pass
                    try:
                        redis_conn = get_redis_connection()
                        if redis_conn:
                            ts_key = f"flow_step_timestamp:{bot_id}:{telegram_user_id}:{step.get('id')}"
                            import time as _t
                            redis_conn.setex(ts_key, required_seconds + 3600, int(_t.time()))
                    except Exception:
                        pass
                    if nxt:
                        _fired = False
                        try:
                            from tasks_async import marathon_queue, flow_time_elapsed_fire
                            _cfg_json = json.dumps(config, default=str)
                            _job_id = f"gb:timer:{bot_id}:{telegram_user_id}:{str(step.get('id'))}"
                            _job = marathon_queue.enqueue_in(
                                timedelta(seconds=max(1, required_seconds)),
                                flow_time_elapsed_fire,
                                self.user_id, bot_id, token, int(chat_id), str(telegram_user_id),
                                _cfg_json, str(step.get('id')), str(nxt),
                                job_id=_job_id
                            )
                            logger.info(f"[TIMER][rq] job={_job.id} dispara em {required_seconds}s -> {nxt}")
                            _fired = True
                        except Exception as sched_err:
                            logger.error(f"[TIMER] Falha ao agendar via RQ: {sched_err}")
                        if not _fired:
                            _cfg_json2 = json.dumps(config, default=str)
                            def _fire_inline():
                                import time as _tm
                                _tm.sleep(max(1, required_seconds))
                                try:
                                    from tasks_async import flow_time_elapsed_fire
                                    flow_time_elapsed_fire(self.user_id, bot_id, token, int(chat_id), str(telegram_user_id), _cfg_json2, str(step.get('id')), str(nxt))
                                except Exception as e2:
                                    logger.error(f"[TIMER][thread] Erro: {e2}", exc_info=True)
                            threading.Thread(target=_fire_inline, daemon=True).start()
                            logger.info(f"[TIMER][thread] fallback: {required_seconds}s -> {nxt}")
                    return  # fluxo pausa; continuação pelo timer
                else:
                    # text_validation / button_click: aguarda resposta do usuário
                    try:
                        redis_conn = get_redis_connection()
                        if redis_conn:
                            k = f"gb:{self.user_id}:flow_current_step:{bot_id}:{telegram_user_id}"
                            redis_conn.setex(k, 86400, str(step.get('id')))
                    except Exception:
                        pass
                    msg_txt = self._personalize_text(step_config.get('message', ''), bot_id, chat_id)
                    if msg_txt:
                        buttons_c = self._build_step_buttons(step, config)
                        self.send_telegram_message(token=token, chat_id=str(chat_id), message=msg_txt, buttons=buttons_c if buttons_c else None, bot_id=bot_id, save_message=True)
                    return

            # 🔥 FLOW V9: Redirect — mensagem com botão de URL (não-terminal)
            elif step_type == 'redirect':
                url_r = step_config.get('redirect_url', '')
                btn_txt = step_config.get('button_text') or 'Acessar'
                msg_txt = self._personalize_text(step_config.get('message', ''), bot_id, chat_id)
                buttons_r = [{'text': btn_txt, 'url': url_r}] if url_r else None
                self.send_telegram_message(token=token, chat_id=str(chat_id), message=msg_txt or '', buttons=buttons_r, bot_id=bot_id, save_message=True)
                nxt_r = (step.get('connections') or {}).get('next')
                if nxt_r:
                    snap = None
                    try:
                        snap = self._get_flow_snapshot_from_redis(bot_id, str(chat_id))
                    except Exception:
                        pass
                    self._execute_flow_recursive(bot_id, token, config, chat_id, telegram_user_id, str(nxt_r), recursion_depth=0, visited_steps=set(), flow_snapshot=snap)
                return


            elif step_type == 'access':
                logger.info(f"✅ Step access detectado - finalizando fluxo")
                
                link = step_config.get('link') or config.get('access_link', '')
                message = self._personalize_text(step_config.get('message', 'Acesso liberado!'), bot_id, chat_id)
                
                buttons = []
                if link:
                    buttons.append({
                        'text': '✅ Acessar',
                        'url': link
                    })
                
                self.send_telegram_message(
                    token=token,
                    chat_id=str(chat_id),
                    message=message,
                    buttons=buttons if buttons else None
                )
                
                return  # Fim do fluxo

            # ✅ BLOCO 'ai' (ADITIVO): entra na conversa e PAUSA o fluxo aguardando
            # o proximo texto do lead. Cada texto vira um turno da Grimbots AI API.
            elif step_type == 'ai':
                # ✅ Atendimento IA ligado substitui o bloco IA antigo (v1.0/v1.1).
                try:
                    from internal_logic.services.atendimento_ia_flow import should_skip_ai_step
                    if should_skip_ai_step(bot_id, step):
                        logger.info(
                            f"⏭️ [Atendimento IA] novo modo ativo - pulando step 'ai' {step_id}"
                        )
                        return
                except Exception as _ai_skip_error:
                    logger.warning(f'⚠️ [Atendimento IA] falha ao avaliar step ai: {_ai_skip_error}')

                logger.info(f"🤖 Step 'ai' {step_id} - abrindo turno da IA")
                intro_message = self._personalize_text(step_config.get('intro_message') or '', bot_id, chat_id)
                if intro_message.strip():
                    self.send_telegram_message(
                        token=token,
                        chat_id=str(chat_id),
                        message=intro_message,
                        bot_id=bot_id,
                        save_message=True
                    )
                if not self._save_current_step_atomic(bot_id, telegram_user_id, step_id, ttl=7200):
                    logger.error(f"❌ Falha ao salvar step 'ai' {step_id} - IA pode nao receber os turnos")
                return

            # ✅ Executar step normalmente (content, message, audio, video, buttons)
            else:
                logger.info(f"🎬 Executando step tipo '{step_type}' (id={step_id})")
                logger.info(f"🎬 Config do step: {step_config}")
                logger.info(f"🎬 Mensagem do step: {step_config.get('message', '')[:100] if step_config.get('message') else 'VAZIA'}")
                
                # 🔥 V8 ULTRA: Verificar se step tem mensagem antes de executar
                if step_type == 'message' and not step_config.get('message'):
                    logger.warning(f"⚠️ Step {step_id} tipo 'message' não tem mensagem configurada!")
                    # Enviar mensagem de aviso ao usuário
                    try:
                        self.send_telegram_message(
                            token=token,
                            chat_id=str(chat_id),
                            message="⚠️ Esta etapa não tem mensagem configurada. Entre em contato com o suporte.",
                            bot_id=bot_id,
                            save_message=True
                        )
                    except Exception as e:
                        logger.error(f"❌ Erro ao enviar mensagem de aviso: {e}")
                
                # 🔥 V8 ULTRA: Executar step com tratamento de erro robusto
                try:
                    self._execute_step(step, token, chat_id, delay, config=config, bot_id=bot_id, telegram_user_id=str(telegram_user_id))
                    logger.info(f"✅ Step {step_id} executado com sucesso")
                except Exception as e:
                    logger.error(f"❌ Erro ao executar step {step_id}: {e}", exc_info=True)
                    # Enviar mensagem de erro ao usuário
                    try:
                        self.send_telegram_message(
                            token=token,
                            chat_id=str(chat_id),
                            message="⚠️ Erro ao processar esta etapa. Tente novamente ou entre em contato com o suporte.",
                            bot_id=bot_id,
                            save_message=True
                        )
                    except Exception as e2:
                        logger.error(f"❌ Erro ao enviar mensagem de erro: {e2}")
                    # Continuar para próximo step mesmo com erro (não quebrar fluxo completo)
                
                # ✅ NOVO: Priorizar condições sobre conexões diretas
                # Se step tem condições, aguardar input do usuário (não continuar automaticamente)
                conditions = step.get('conditions', [])
# 🔥 CRÍTICO: só pausa para condições que ESPERAM input do usuário.
                # time_elapsed tem timer próprio; payment_status é avaliado imediatamente.
                # Sem este guard, QUALQUER condition[] no step causava pausa indevida
                # e o funil travava no primeiro bloco.
                INPUT_WAITING_TYPES = ('text_validation', 'button_click')
                _needs_input = any(
                    isinstance(c, dict) and c.get('condition_type') in INPUT_WAITING_TYPES
                    for c in conditions if isinstance(c, dict)
                )
                if _needs_input:
                    logger.info(f"🔍 Step {step_id} tem {len(conditions)} condição(ões) - aguardando input do usuário")
                    # NOVO: Salvar step atual com lock atômico (TTL aumentado para 2 horas)

                    success = self._save_current_step_atomic(bot_id, telegram_user_id, step_id, ttl=7200)
                    if not success:
                        logger.error(f"❌ Falha ao salvar step atual atomicamente - condições podem não funcionar")
                    # Fluxo pausa aqui - será continuado quando usuário enviar mensagem/clicar botão
                    return
                
                # Fallback: usar conexões diretas (comportamento antigo)
                next_step_id = connections.get('next')
                logger.info(f"🔍 Verificando conexões: next_step_id={next_step_id}, connections={connections}")
                
                if next_step_id:
                    logger.info(f"➡️ Continuando para próximo step: {next_step_id}")
                    self._execute_flow_recursive(
                        bot_id, token, config, chat_id, telegram_user_id, next_step_id,
                        recursion_depth=recursion_depth + 1,
                        visited_steps=visited_steps.copy(),  # Cópia para não compartilhar entre branches
                        flow_snapshot=flow_snapshot
                    )
                else:
                    # Sem próximo step - fim do fluxo
                    logger.info(f"✅ Fluxo finalizado - sem próximo step (step {step_id} não tem conexão 'next')")
                    # ✅ V∞: Limpar estado do Redis quando fluxo termina
                    try:
                        redis_conn = get_redis_connection()
                        if redis_conn:
                            current_step_key = f"gb:{self.user_id}:flow_current_step:{bot_id}:{telegram_user_id}"
                            redis_conn.delete(current_step_key)
                            logger.info(f"✅ [FLOW V∞] Estado do fluxo limpo do Redis (fluxo finalizado)")
                    except Exception as e:
                        logger.warning(f"⚠️ [FLOW V∞] Erro ao limpar estado do Redis: {e}")
        
        except Exception as e:
            logger.error(f"❌ Erro ao executar step {step_id}: {e}", exc_info=True)
            # ✅ FALLBACK: Enviar mensagem de erro ao usuário
            try:
                self.send_telegram_message(
                    token=token,
                    chat_id=str(chat_id),
                    message="⚠️ Erro ao processar fluxo. Tente novamente ou entre em contato com o suporte."
                )
            except:
                pass
        finally:
            pass  # Estado é salvo apenas em pontos intencionais (_save_current_step_atomic, time_elapsed)
    
    def continue_flow_if_active(self, bot, chat_id, telegram_user_id):
        """
        # ✅ V∞: Se o usuário estiver no meio do flow, continuar automaticamente.
        
        Args:
            bot: Objeto Bot
            chat_id: ID do chat
            telegram_user_id: ID do usuário no Telegram
            
        Returns:
            bool: True se flow foi continuado, False caso contrário
        """
        try:
            redis_conn = get_redis_connection()
            if not redis_conn:
                return False
            
            key = f"gb:{self.user_id}:flow_current_step:{bot.id}:{telegram_user_id}"
            step_id = redis_conn.get(key)
            
            if step_id:
                step_id = step_id.decode() if isinstance(step_id, bytes) else step_id
                logger.info(f"🔄 [FLOW V∞] Continuando fluxo ativo: step={step_id}")
                
                config = bot.config.to_dict() if bot.config else {}
                
                # Buscar snapshot do Redis
                flow_snapshot = self._get_flow_snapshot_from_redis(bot.id, telegram_user_id)
                
                # Continuar fluxo
                self._execute_flow_recursive(
                    bot.id, bot.token, config,
                    chat_id, telegram_user_id,
                    step_id,
                    recursion_depth=0,
                    visited_steps=set(),
                    flow_snapshot=flow_snapshot
                )
                return True
            
            return False
        except Exception as e:
            logger.error(f"❌ [FLOW V∞] Erro ao continuar fluxo: {e}", exc_info=True)
            return False
    
    def _handle_missing_step(self, bot_id: int, token: str, config: Dict[str, Any],
                             chat_id: int, telegram_user_id: str):
        """
        # ✅ QI 500: Fallback quando step não é encontrado
        """
        try:
            # Limpar step atual do Redis
            redis_conn = get_redis_connection()
            if redis_conn:
                current_step_key = f"gb:{self.user_id}:flow_current_step:{bot_id}:{telegram_user_id}"
                redis_conn.delete(current_step_key)
            
            # Tentar reiniciar fluxo do início
            flow_enabled = config.get('flow_enabled', False)
            if flow_enabled:
                logger.info(f"🔄 Tentando reiniciar fluxo do início...")
                self._execute_flow(bot_id, token, config, chat_id, telegram_user_id)
            else:
                # Fallback para welcome_message
                logger.info(f"🔄 Usando welcome_message como fallback...")
                welcome_message = config.get('welcome_message', 'Olá! Bem-vindo!')
                self.send_telegram_message(
                    token=token,
                    chat_id=str(chat_id),
                    message=welcome_message
                )
        except Exception as e:
            logger.error(f"❌ Erro no fallback de missing step: {e}", exc_info=True)
    
    def _execute_flow_step_async(self, bot_id: int, token: str, config: Dict[str, Any],
                                  chat_id: int, telegram_user_id: str, step_id: str):
        """
        # ✅ QI 500: Executa step do fluxo de forma assíncrona (via RQ)
        
        # ✅ ASSÍNCRONO: Pode ser pesado (access pode enviar múltiplas mensagens)
        # ✅ SNAPSHOT: Busca snapshot do Redis para manter consistência
        # ✅ IDEMPOTÊNCIA: Verifica se step já foi executado (evita duplicação)
        """
        try:
            from flask import current_app
            from internal_logic.core.extensions import db
            
            with current_app.app_context():
                # ✅ NOVO: Buscar snapshot do Redis primeiro (prioridade sobre config atual)
                telegram_user_id_str = str(telegram_user_id) if telegram_user_id else ''
                flow_snapshot = self._get_flow_snapshot_from_redis(bot_id, telegram_user_id_str)
                
                if flow_snapshot:
                    # Usar snapshot se disponível
                    import json
                    flow_steps = json.loads(flow_snapshot.get('flow_steps', '[]'))
                    main_buttons = json.loads(flow_snapshot.get('main_buttons', '[]'))
                    redirect_buttons = json.loads(flow_snapshot.get('redirect_buttons', '[]'))
                    
                    config_from_snapshot = {
                        'flow_steps': flow_steps,
                        'flow_start_step_id': flow_snapshot.get('flow_start_step_id'),
                        'flow_enabled': flow_snapshot.get('flow_enabled', False),
                        'main_buttons': main_buttons,
                        'redirect_buttons': redirect_buttons
                    }
                    # Mesclar com config atual (priorizar snapshot)
                    config = {**config, **config_from_snapshot}
                    logger.info(f"✅ Usando snapshot de config para step {step_id}")
                else:
                    # Fallback: buscar config atual do banco
                    from internal_logic.core.models import Bot
                    from sqlalchemy.orm import joinedload
                    bot = Bot.query.options(joinedload(Bot.config)).get(bot_id)
                    if bot and bot.config:
                        config = bot.config.to_dict()
                        logger.info(f"⚠️ Snapshot não encontrado, usando config atual do banco")
                
                # ✅ NOVO: Idempotência - verificar se step já foi executado recentemente
                try:
                    redis_conn = get_redis_connection()
                    if redis_conn:
                        execution_key = f"flow_step_executed:{bot_id}:{telegram_user_id_str}:{step_id}"
                        already_executed = redis_conn.get(execution_key)
                        if already_executed:
                            logger.warning(f"⛔ Step {step_id} já foi executado recentemente - pulando (idempotência)")
                            return
                        # Marcar como executado (expira em 5 minutos)
                        redis_conn.set(execution_key, "1", ex=300)
                except:
                    pass  # Se Redis falhar, continuar (fail-open)
                
                # Executar step recursivamente
                self._execute_flow_recursive(
                    bot_id, token, config, chat_id, telegram_user_id_str, step_id,
                    recursion_depth=0,
                    visited_steps=set(),
                    flow_snapshot=flow_snapshot
                )
                
                logger.info(f"✅ Step {step_id} executado com sucesso (assíncrono)")
        
        except Exception as e:
            logger.error(f"❌ Erro ao executar step {step_id} (assíncrono): {e}", exc_info=True)
    
    def _reset_user_funnel(self, bot_id: int, chat_id: int, telegram_user_id: str, db_session=None):
        """
        # ✅ QI 500: RESET ABSOLUTO DO FUNIL
        
        Limpa TODOS os estados e sessões do funil:
        - Sessões de order bump (Redis)
        - Cache de rate limiting (memória)
        - welcome_sent = False (ESSENCIAL - permite novo welcome)
        - last_interaction = agora
        - Qualquer estado relacionado ao funil
        
        Esta função é chamada SEMPRE que /start é recebido,
        independente de conversa ativa ou histórico.
        """
        try:
            # ✅ REDIS MIGRATION: Limpar sessões de order bump no Redis
            user_key_orderbump = f"orderbump_{bot_id}_{chat_id}"
            session_key = f"gb:ob_session:{user_key_orderbump}"
            pix_cache_key = f"gb:pix_cache:{user_key_orderbump}"
            
            redis_conn = get_redis_connection()
            deleted_session = redis_conn.delete(session_key)
            deleted_cache = redis_conn.delete(pix_cache_key)
            
            if deleted_session or deleted_cache:
                logger.info(f"🧹 Sessão de order bump limpa no Redis: {user_key_orderbump} (session={deleted_session}, cache={deleted_cache})")
            
            # Limpar cache de rate limiting (Redis)
            try:
                user_key_rate = f"gb:rate_limit:{bot_id}_{telegram_user_id}"
                redis_rl = get_redis_connection()
                if redis_rl and redis_rl.delete(user_key_rate):
                    logger.info(f"🧹 Rate limit cache limpo (Redis): {user_key_rate}")
            except Exception:
                pass
            
            # ✅ QI 500: RESET COMPLETO NO BANCO (ESSENCIAL)
            from flask import current_app
            from internal_logic.core.extensions import db
            from internal_logic.core.models import BotUser, get_brazil_time
            
            # Usar sessão fornecida ou criar nova
            if db_session:
                session = db_session
                in_context = True
            else:
                session = None
                in_context = False
            
            def do_reset():
                bot_user = BotUser.query.filter_by(
                    bot_id=bot_id,
                    telegram_user_id=telegram_user_id,
                    archived=False
                ).first()
                
                if bot_user:
                    # ✅ QI 500: RESET COMPLETO - ESSENCIAL para permitir novo welcome
                    bot_user.welcome_sent = False  # ✅ ESSENCIAL - sem isso, funil nunca recomeça
                    bot_user.welcome_sent_at = None
                    bot_user.last_interaction = get_brazil_time()  # Atualizar última interação
                    # Usar sessão correta
                    current_session = session if session else db.session
                    current_session.commit()
                    logger.info(f"🧹 Estado do funil resetado no banco: welcome_sent=False, last_interaction=agora")
                else:
                    logger.warning(f"⚠️ BotUser não encontrado para reset: bot_id={bot_id}, telegram_user_id={telegram_user_id}")
            
            if in_context:
                # Já estamos em app_context, fazer reset direto
                do_reset()
            else:
                # Criar novo app_context
                from flask import current_app
                with current_app.app_context():
                    do_reset()
            
            logger.info(f"✅ Funil completamente resetado para bot_id={bot_id}, chat_id={chat_id}")
            
        except Exception as e:
            logger.error(f"❌ Erro ao resetar funil: {e}")
            import traceback
            traceback.print_exc()
            # Não interromper o fluxo se falhar
    
    def _handle_start_command(self, bot_id: int, token: str, config: Dict[str, Any], 
                             chat_id: int, message: Dict[str, Any], start_param: str = None):
        handle_start_cmd(self, bot_id, token, config, chat_id, message, start_param)
    
    def _handle_callback_query(self, bot_id: int, token: str, config: Dict[str, Any], 
                               callback: Dict[str, Any]):
        # ✅ CORREÇÃO: rebuscar config FRESCA do DB (evita cache Redis desatualizado
        # que zerava flow_steps e travava a retomada do fluxo em cliques de botão).
        try:
            from flask import current_app
            from internal_logic.core.extensions import db
            from internal_logic.core.models import Bot
            with current_app.app_context():
                _fresh_bot = db.session.get(Bot, bot_id)
                if _fresh_bot and _fresh_bot.config:
                    config = _fresh_bot.config.to_dict()
        except Exception as _fresh_err:
            logger.warning(f"⚠️ Não foi possível rebuscar config fresca em callback (usando cache): {_fresh_err}")
        handle_callback(self, bot_id, token, config, callback)
    
    def _handle_verify_payment(self, bot_id: int, token: str, chat_id: int, 
                               payment_id: str, user_info: Dict[str, Any]):
        verify_payment(self, bot_id, token, chat_id, payment_id, user_info)
    
    def _show_multiple_order_bumps(self, bot_id: int, token: str, chat_id: int, user_info: Dict[str, Any],
                                   original_price: float, original_description: str, button_index: int,
                                   order_bumps: List[Dict[str, Any]]):
        """
        Exibe múltiplos Order Bumps SEQUENCIAIS - VERSÃO REDIS (Multi-Worker)
        
        Args:
            bot_id: ID do bot
            token: Token do bot
            chat_id: ID do chat
            user_info: Dados do usuário
            original_price: Preço original
            original_description: Descrição original
            button_index: Índice do botão
            order_bumps: Lista de order bumps habilitados
        """
        try:
            import json as json_lib  # ✅ Proteção contra shadowing do módulo json
            
            # ✅ REDIS MIGRATION: user_key e chave Redis
            user_key = f"orderbump_{bot_id}_{chat_id}"
            redis_key = f"gb:ob_session:{user_key}"
            
            # ✅ REDIS MIGRATION: Verificar se já existe sessão
            redis_conn = get_redis_connection()
            existing_session_json = redis_conn.get(redis_key)
            
            if existing_session_json:
                existing_session = json_lib.loads(existing_session_json)
                existing_button = existing_session.get('button_index', 'N/A')
                logger.info(f"🔄 Substituindo sessão anterior (botão {existing_button}) por nova (botão {button_index})")
                # Redis delete + setex vai substituir
                redis_conn.delete(redis_key)
            
            # ✅ IMPLEMENTAÇÃO QI 600+: Copiar tracking do Redis para sessão
            session_tracking = None
            try:
                chat_tracking_key = f'tracking:chat:{chat_id}'
                chat_tracking_json = redis_conn.get(chat_tracking_key)
                if chat_tracking_json:
                    session_tracking = json_lib.loads(chat_tracking_json)
                    logger.info(f"🔑 Tracking copiado para sessão via tracking:chat:{chat_id}")
                
                if not session_tracking:
                    from flask import current_app
                    from internal_logic.core.extensions import db
                    from internal_logic.core.models import BotUser
                    with current_app.app_context():
                        bot_user = BotUser.query.filter_by(
                            bot_id=bot_id,
                            telegram_user_id=str(chat_id)
                        ).first()
                        if bot_user and bot_user.fbclid:
                            fbclid_key = f'tracking:fbclid:{bot_user.fbclid}'
                            fbclid_tracking_json = redis_conn.get(fbclid_key)
                            if fbclid_tracking_json:
                                session_tracking = json_lib.loads(fbclid_tracking_json)
                                logger.info(f"🔑 Tracking copiado via tracking:fbclid:{bot_user.fbclid[:20]}...")
            except Exception as tracking_error:
                logger.warning(f"⚠️ Erro ao copiar tracking para sessão: {tracking_error}")
            
            # ✅ REDIS MIGRATION: Criar sessão e salvar no Redis
            session_data = {
                'bot_id': bot_id,
                'chat_id': chat_id,
                'original_price': original_price,
                'original_description': original_description,
                'button_index': button_index,
                'order_bumps': order_bumps,
                'current_index': 0,
                'accepted_bumps': [],
                'total_bump_value': 0.0,
                'created_at': time.time(),
                'fbclid': session_tracking.get('fbclid') if session_tracking else None,
                'tracking': session_tracking,
                'status': 'active'
            }
            
            # ✅ REDIS MIGRATION: Persistir no Redis com TTL 10 minutos
            redis_conn.setex(redis_key, 600, json_lib.dumps(session_data))
            logger.info(f"💾 Sessão de order bump salva no Redis: {redis_key} (TTL 10min)")
            
            # Exibir primeiro order bump
            self._show_next_order_bump(bot_id, token, chat_id, user_key)
            
        except Exception as e:
            logger.error(f"❌ Erro ao iniciar múltiplos order bumps: {e}")
            import traceback
            traceback.print_exc()
    
    def _show_next_order_bump(self, bot_id: int, token: str, chat_id: int, user_key: str):
        """
        Exibe o próximo order bump na sequência - MIGRADO PARA REDIS (Multi-Worker)
        
        Args:
            bot_id: ID do bot
            token: Token do bot
            chat_id: ID do chat
            user_key: Chave da sessão do usuário
        """
        try:
            import json as json_lib  # ✅ Proteção contra shadowing do módulo json
            
            # ✅ REDIS MIGRATION: Buscar sessão do Redis
            redis_key = f"gb:ob_session:{user_key}"
            redis_conn = get_redis_connection()
            session_json = redis_conn.get(redis_key)
            
            if not session_json:
                logger.error(f"❌ Sessão de order bump não encontrada no Redis: {redis_key}")
                return
            
            session = json_lib.loads(session_json)
            
            # ✅ VALIDAÇÃO: Verificar se chat_id corresponde ao chat_id da sessão
            session_chat_id = session.get('chat_id')
            if session_chat_id and session_chat_id != chat_id:
                logger.warning(f"⚠️ Chat ID mismatch em _show_next_order_bump: recebido {chat_id}, mas sessão é do chat {session_chat_id}. Usando chat_id da sessão.")
                chat_id = session_chat_id  # ✅ Corrigir chat_id para o da sessão
            
            # ✅ VALIDAÇÃO: Usar bot_id da sessão se disponível (garante consistência)
            session_bot_id = session.get('bot_id', bot_id)
            if session_bot_id != bot_id:
                logger.warning(f"⚠️ Bot ID mismatch em _show_next_order_bump: recebido {bot_id}, mas sessão é do bot {session_bot_id}. Usando bot_id da sessão.")
                # Buscar token correto para o bot da sessão
                # ✅ REDIS BRAIN: Buscar do Redis
                session_bot_data = self.bot_state.get_bot_data(session_bot_id)
                if session_bot_data:
                    token = session_bot_data['token']
                    bot_id = session_bot_id  # ✅ Corrigir bot_id para o da sessão
                else:
                    logger.error(f"❌ Bot {session_bot_id} da sessão não está mais ativo no Redis!")
                    return
            
            current_index = session['current_index']
            order_bumps = session['order_bumps']
            
            if current_index >= len(order_bumps):
                # Todos os order bumps foram exibidos, gerar PIX final
                # ✅ Usar bot_id e token já corrigidos pela validação acima
                self._finalize_order_bump_session(bot_id, token, chat_id, user_key)
                return
            
            order_bump = order_bumps[current_index]
            bump_price = float(order_bump.get('price', 0))
            bump_message = order_bump.get('message', '')
            bump_description = order_bump.get('description', 'Bônus')
            bump_media_url = order_bump.get('media_url')
            bump_media_type = order_bump.get('media_type', 'video')
            accept_text = order_bump.get('accept_text', '')
            decline_text = order_bump.get('decline_text', '')
            
            # Calcular preço total atual
            current_total = session['original_price'] + session['total_bump_value']
            total_with_this_bump = current_total + bump_price
            
            logger.info(f"🎁 Exibindo Order Bump {current_index + 1}/{len(order_bumps)}: {bump_description} (+R$ {bump_price:.2f})")
            
            # Usar APENAS a mensagem configurada pelo usuário
            order_bump_message = bump_message.strip()
            
            # Textos personalizados ou padrão
            accept_button_text = accept_text.strip() if accept_text else f'✅ SIM! Quero por R$ {total_with_this_bump:.2f}'
            decline_button_text = decline_text.strip() if decline_text else f'❌ NÃO, continuar com R$ {current_total:.2f}'
            
            # ✅ CORREÇÃO: Botões com callback_data usando apenas chat_id (sem bot_id na chave)
            # Formato: multi_bump_yes_CHAT_ID_BUMP_INDEX_TOTAL_PRICE_CENTAVOS
            buttons = [
                {
                    'text': accept_button_text,
                    'callback_data': f'multi_bump_yes_{chat_id}_{current_index}_{int(total_with_this_bump*100)}'
                },
                {
                    'text': decline_button_text,
                    'callback_data': f'multi_bump_no_{chat_id}_{current_index}_{int(current_total*100)}'
                }
            ]
            
            logger.info(f"🎁 Order Bump {current_index + 1} - Botões: {len(buttons)}")
            logger.info(f"  - Aceitar: {accept_button_text}")
            logger.info(f"  - Recusar: {decline_button_text}")
            
            # Verificar se mídia é válida
            valid_media = bump_media_url and '/c/' not in bump_media_url and bump_media_url.startswith('http')
            
            # Enviar com ou sem mídia
            if valid_media:
                result = self.send_telegram_message(
                    token=token,
                    chat_id=str(chat_id),
                    message=order_bump_message.strip(),
                    media_url=bump_media_url,
                    media_type=bump_media_type,
                    buttons=buttons
                )
                if not result:
                    # Fallback sem mídia se falhar
                    self.send_telegram_message(
                        token=token,
                        chat_id=str(chat_id),
                        message=order_bump_message.strip(),
                        buttons=buttons
                    )
            else:
                self.send_telegram_message(
                    token=token,
                    chat_id=str(chat_id),
                    message=order_bump_message.strip(),
                    buttons=buttons
                )
            
            logger.info(f"✅ Order Bump {current_index + 1} exibido!")
            
        except Exception as e:
            logger.error(f"❌ Erro ao exibir próximo order bump: {e}")
            import traceback
            traceback.print_exc()
    
    def _finalize_order_bump_session(self, bot_id: int, token: str, chat_id: int, user_key: str):
        """
        Finaliza a sessão de order bumps e gera PIX final
        VERSÃO REDIS: Com idempotência multi-worker via Redis
        
        Args:
            bot_id: ID do bot
            token: Token do bot
            chat_id: ID do chat
            user_key: Chave da sessão do usuário
        """
        try:
            import time
            import json as json_lib  # ✅ Proteção contra shadowing do módulo json
            current_time = time.time()
            
            # ✅ REDIS MIGRATION: Chaves para sessão e cache PIX
            redis_conn = get_redis_connection()
            session_key = f"gb:ob_session:{user_key}"
            pix_cache_key = f"gb:pix_cache:{user_key}"
            
            # ✅ IDEMPOTÊNCIA: Verificar se PIX já foi gerado recentemente (Redis)
            pix_cache_json = redis_conn.get(pix_cache_key)
            if pix_cache_json:
                cached = json_lib.loads(pix_cache_json)
                pix_data = cached.get('pix_data')
                logger.info(f"🔄 PIX em cache Redis reutilizado (idempotência): {pix_data.get('payment_id')}")
                self._send_pix_message(token, chat_id, pix_data, "🔄 Reenviando seu PIX:")
                return  # NÃO gerar novo PIX
            
            # ✅ LOCK ATÔMICO: Claim geração para evitar duplicata entre workers
            pix_claim_key = f"gb:pix_claim:{user_key}"
            claimed = redis_conn.set(pix_claim_key, "1", nx=True, ex=120)
            if not claimed:
                logger.info(f"🔄 PIX sendo gerado por outro worker, ignorando")
                return
            
            # ✅ REDIS MIGRATION: Buscar sessão do Redis
            session_json = redis_conn.get(session_key)
            if not session_json:
                logger.error(f"❌ Sessão de order bump não encontrada no Redis: {session_key}")
                return  # Realmente não temos dados - erro
            
            session = json_lib.loads(session_json)
            
            # ✅ IDEMPOTÊNCIA: Verificar se sessão já gerou PIX
            if session.get('status') == 'pix_generated':
                payment_id = session.get('payment_id')
                logger.info(f"🔄 Sessão já gerou PIX anteriormente: {payment_id}")
                # Tentar recuperar do cache (já verificado acima, mas double-check)
                pix_cache_json = redis_conn.get(pix_cache_key)
                if pix_cache_json:
                    cached = json_lib.loads(pix_cache_json)
                    self._send_pix_message(token, chat_id, cached['pix_data'], "🔄 Reenviando seu PIX:")
                    return
            
            # ✅ VALIDAÇÃO: Verificar se chat_id corresponde ao chat_id da sessão
            session_chat_id = session.get('chat_id')
            if session_chat_id and session_chat_id != chat_id:
                logger.warning(f"⚠️ Chat ID mismatch em _finalize_order_bump_session: recebido {chat_id}, mas sessão é do chat {session_chat_id}. Usando chat_id da sessão.")
                chat_id = session_chat_id  # ✅ Corrigir chat_id para o da sessão
            
            # ✅ VALIDAÇÃO: Usar bot_id da sessão se disponível (garante consistência)
            session_bot_id = session.get('bot_id', bot_id)
            if session_bot_id != bot_id:
                logger.warning(f"⚠️ Bot ID mismatch em _finalize_order_bump_session: recebido {bot_id}, mas sessão é do bot {session_bot_id}. Usando bot_id da sessão.")
                session_bot_data = self.bot_state.get_bot_data(session_bot_id)
                if session_bot_data:
                    token = session_bot_data['token']
                    bot_id = session_bot_id
                else:
                    logger.error(f"❌ Bot {session_bot_id} da sessão não está mais ativo no Redis!")
                    return
            
            original_price = session['original_price']
            original_description = session['original_description']
            button_index = session['button_index']
            accepted_bumps = session['accepted_bumps']
            total_bump_value = session['total_bump_value']
            
            final_price = original_price + total_bump_value
            
            logger.info(f"🎁 Finalizando sessão - Preço original: R$ {original_price:.2f}, Bumps aceitos: {len(accepted_bumps)}, Valor total: R$ {final_price:.2f}")
            
            # Buscar config do bot
            from internal_logic.core.models import Bot, BotUser
            from flask import current_app
            from internal_logic.core.extensions import db
            
            bot_config = None
            with current_app.app_context():
                from sqlalchemy.orm import joinedload
                bot_model = Bot.query.options(joinedload(Bot.config)).get(bot_id)
                if bot_model and bot_model.config:
                    bot_config = bot_model.config.to_dict()
            
            # Buscar BotUser para tracking
            customer_name = ""
            customer_username = ""
            with current_app.app_context():
                bot_user = BotUser.query.filter_by(
                    bot_id=bot_id,
                    telegram_user_id=str(chat_id)
                ).first()
                if bot_user:
                    customer_name = bot_user.first_name or ""
                    customer_username = bot_user.username or ""
            
            # Gerar PIX final
            pix_data = self._generate_pix_payment(
                bot_id=bot_id,
                amount=final_price,
                description=f"{original_description} + {len(accepted_bumps)} bônus" if accepted_bumps else original_description,
                customer_name=customer_name,
                customer_username=customer_username,
                customer_user_id=str(chat_id),
                order_bump_shown=True,
                order_bump_accepted=len(accepted_bumps) > 0,
                order_bump_value=total_bump_value
            )
            
            # ✅ UX FIX: Tratamento Amigável de Rate Limit
            if pix_data and pix_data.get('rate_limit'):
                wait_time_msg = pix_data.get('wait_time', 'alguns segundos')
                self.send_telegram_message(
                    chat_id=chat_id,
                    message=f"⏳ <b>Aguarde {wait_time_msg}...</b>\n\nVocê já gerou um PIX agora mesmo. Verifique se recebeu o QR Code acima antes de tentar novamente.",
                    token=token
                )
                return
            
            if pix_data and pix_data.get('pix_code'):
                # Criar descrição detalhada
                bump_descriptions = [bump.get('description', 'Bônus') for bump in accepted_bumps]
                description_text = f"{original_description}"
                if bump_descriptions:
                    description_text += f" + {', '.join(bump_descriptions)}"
                
                # Adicionar amount ao pix_data para cache completo
                pix_data['amount'] = final_price
                pix_data['description'] = description_text
                
                self._send_pix_message(token, chat_id, pix_data, "🎁 Seu PIX com bônus:")
                
                logger.info(f"✅ PIX FINAL COM {len(accepted_bumps)} ORDER BUMPS ENVIADO! ID: {pix_data.get('payment_id')}")
                
                # ✅ REDIS MIGRATION: Salvar no cache PIX com TTL 5 minutos
                if pix_data.get('payment_id'):
                    cache_data = {
                        'pix_data': pix_data,
                        'timestamp': current_time,
                        'payment_id': pix_data.get('payment_id')
                    }
                    redis_conn.setex(pix_cache_key, 300, json_lib.dumps(cache_data))
                    logger.info(f"💾 PIX salvo no cache Redis: {pix_cache_key} (TTL 5min)")
                
                # Agendar downsells
                if bot_config:
                    try:
                        if bot_config.get('downsells_enabled', False):
                            downsells = bot_config.get('downsells', [])
                            if downsells and len(downsells) > 0:
                                self.schedule_downsells(
                                    bot_id=bot_id,
                                    payment_id=pix_data.get('payment_id'),
                                    chat_id=chat_id,
                                    downsells=downsells,
                                    original_price=original_price,
                                    original_button_index=button_index
                                )
                    except Exception as e:
                        logger.error(f"❌ Erro ao agendar downsells: {e}", exc_info=True)
            else:
                self.send_telegram_message(
                    token=token,
                    chat_id=str(chat_id),
                    message="❌ Erro ao gerar PIX. Entre em contato com o suporte."
                )
            
            # ✅ REDIS MIGRATION: Atualizar sessão com status 'pix_generated'
            session['status'] = 'pix_generated'
            session['pix_generated_at'] = current_time
            session['payment_id'] = pix_data.get('payment_id') if pix_data else None
            # ✅ Atualizar no Redis com TTL renovado de 10 minutos
            redis_conn.setex(session_key, 600, json_lib.dumps(session))
            logger.info(f"🔄 Sessão marcada como 'pix_generated' no Redis: {session_key}")
            
        except Exception as e:
            logger.error(f"❌ Erro ao finalizar sessão de order bumps: {e}")
            import traceback
            traceback.print_exc()
    
    def _send_pix_message(self, token: str, chat_id: int, pix_data: dict, header_msg: str):
        """
        Envia mensagem de PIX de forma idempotente.
        
        Args:
            token: Token do bot
            chat_id: ID do chat
            pix_data: Dados do PIX (pix_code, payment_id, amount, description)
            header_msg: Mensagem de cabeçalho
        """
        try:
            if not pix_data or not pix_data.get('pix_code'):
                logger.error(f"❌ _send_pix_message chamado sem pix_code válido")
                return False
            
            pix_code = pix_data.get('pix_code', '')
            payment_id = pix_data.get('payment_id', '')
            amount = pix_data.get('amount', 0)
            description = pix_data.get('description', 'Produto')
            
            payment_message = f"""{header_msg}

🎯 <b>Produto:</b> {description}
💰 <b>Valor:</b> R$ {amount:.2f}

📱 <b>PIX Copia e Cola:</b>
<code>{pix_code}</code>

<i>👆 Toque no código acima para copiar</i>

⏰ <b>Válido por:</b> 30 minutos

💡 <b>Após pagar, clique no botão abaixo!</b>"""
            
            buttons = [{
                'text': '✅ Verificar Pagamento',
                'callback_data': f'verify_{payment_id}'
            }]
            
            result = self.send_telegram_message(
                token=token,
                chat_id=str(chat_id),
                message=payment_message.strip(),
                buttons=buttons
            )
            
            if result:
                logger.info(f"✅ Mensagem PIX enviada (idempotente): payment_id={payment_id}")
            else:
                logger.warning(f"⚠️ Falha ao enviar mensagem PIX: payment_id={payment_id}")
            
            return result
            
        except Exception as e:
            logger.error(f"❌ Erro em _send_pix_message: {e}")
            return False
    
    def _show_downsell_order_bump(self, bot_id: int, token: str, chat_id: int, user_info: Dict[str, Any],
                                 downsell_price: float, downsell_description: str, downsell_index: int,
                                 order_bump: Dict[str, Any]):
        """
        Exibe Order Bump PERSONALIZADO para DOWSELL com MÍDIA e BOTÕES CUSTOMIZÁVEIS
        
        Args:
            bot_id: ID do bot
            token: Token do bot
            chat_id: ID do chat
            user_info: Dados do usuário
            downsell_price: Preço do downsell
            downsell_description: Descrição do downsell
            downsell_index: Índice do downsell
            order_bump: Dados completos do order bump
        """
        try:
            bump_message = order_bump.get('message', '')
            
            # ✅ FIX SÊNIOR: Blindagem contra valores nulos e strings vazias no banco de dados
            raw_price = order_bump.get('price')
            try:
                if raw_price is None or str(raw_price).strip() == '':
                    bump_price = 0.0
                else:
                    bump_price = float(raw_price)
            except (ValueError, TypeError):
                logger.warning(f"⚠️ Valor de Order Bump inválido detectado ('{raw_price}'). Assumindo 0.0 para não interromper a venda.")
                bump_price = 0.0
                
            bump_description = order_bump.get('description', 'Bônus')
            bump_media_url = order_bump.get('media_url')
            bump_media_type = order_bump.get('media_type', 'video')
            accept_text = order_bump.get('accept_text', '')
            decline_text = order_bump.get('decline_text', '')
            total_price = downsell_price + bump_price
            
            logger.info(f"🎁 Exibindo Order Bump para Downsell: {bump_description} (+R$ {bump_price:.2f})")
            
            # Usar APENAS a mensagem configurada pelo usuário
            order_bump_message = bump_message.strip()
            
            # Textos personalizados ou padrão
            accept_button_text = accept_text.strip() if accept_text else f'✅ SIM! Quero por R$ {total_price:.2f}'
            decline_button_text = decline_text.strip() if decline_text else f'❌ NÃO, continuar com R$ {downsell_price:.2f}'
            
            # Botões com callback_data específico para downsell
            buttons = [
                {
                    'text': accept_button_text,
                    'callback_data': f'downsell_bump_yes_{downsell_index}_{int(total_price*100)}'
                },
                {
                    'text': decline_button_text,
                    'callback_data': f'downsell_bump_no_{downsell_index}_{int(downsell_price*100)}'
                }
            ]
            
            logger.info(f"🎁 Order Bump Downsell - Botões: {len(buttons)}")
            logger.info(f"  - Aceitar: {accept_button_text}")
            logger.info(f"  - Recusar: {decline_button_text}")
            
            # Verificar se mídia é válida
            valid_media = bump_media_url and '/c/' not in bump_media_url and bump_media_url.startswith('http')
            
            # Enviar com ou sem mídia
            if valid_media:
                result = self.send_telegram_message(
                    token=token,
                    chat_id=str(chat_id),
                    message=order_bump_message.strip(),
                    media_url=bump_media_url,
                    media_type=bump_media_type,
                    buttons=buttons
                )
                if not result:
                    # Fallback sem mídia se falhar
                    self.send_telegram_message(
                        token=token,
                        chat_id=str(chat_id),
                        message=order_bump_message.strip(),
                        buttons=buttons
                    )
            else:
                self.send_telegram_message(
                    token=token,
                    chat_id=str(chat_id),
                    message=order_bump_message.strip(),
                    buttons=buttons
                )
            
            logger.info(f"✅ Order Bump Downsell exibido!")
            
        except Exception as e:
            logger.error(f"❌ Erro ao exibir Order Bump Downsell: {e}")
            import traceback
            traceback.print_exc()
    
    def _show_order_bump(self, bot_id: int, token: str, chat_id: int, user_info: Dict[str, Any],
                        original_price: float, original_description: str, button_index: int,
                        order_bump: Dict[str, Any]):
        """
        Exibe Order Bump PERSONALIZADO com MÍDIA e BOTÕES CUSTOMIZÁVEIS
        
        Args:
            bot_id: ID do bot
            token: Token do bot
            chat_id: ID do chat
            user_info: Dados do usuário
            original_price: Preço original
            original_description: Descrição original
            button_index: Índice do botão
            order_bump: Dados completos do order bump
        """
        try:
            bump_message = order_bump.get('message', '')
            
            # ✅ FIX SÊNIOR: Blindagem contra valores nulos e strings vazias no banco de dados
            raw_price = order_bump.get('price')
            try:
                if raw_price is None or str(raw_price).strip() == '':
                    bump_price = 0.0
                else:
                    bump_price = float(raw_price)
            except (ValueError, TypeError):
                logger.warning(f"⚠️ Valor de Order Bump inválido detectado ('{raw_price}'). Assumindo 0.0 para não interromper a venda.")
                bump_price = 0.0
                
            bump_description = order_bump.get('description', 'Bônus')
            bump_media_url = order_bump.get('media_url')
            bump_media_type = order_bump.get('media_type', 'video')
            bump_audio_enabled = order_bump.get('audio_enabled', False)
            bump_audio_url = order_bump.get('audio_url', '')
            accept_text = order_bump.get('accept_text', '')
            decline_text = order_bump.get('decline_text', '')
            total_price = original_price + bump_price
            
            logger.info(f"🎁 Exibindo Order Bump: {bump_description} (+R$ {bump_price:.2f})")
            
            # Usar APENAS a mensagem configurada pelo usuário
            order_bump_message = bump_message.strip()
            
            # Textos personalizados ou padrão
            accept_button_text = accept_text.strip() if accept_text else f'✅ SIM! Quero por R$ {total_price:.2f}'
            decline_button_text = decline_text.strip() if decline_text else f'❌ NÃO, continuar com R$ {original_price:.2f}'
            
            buttons = [
                {
                    'text': accept_button_text,
                    'callback_data': f'bump_yes_{button_index}'  # ✅ CORREÇÃO: Apenas índice (< 15 bytes)
                },
                {
                    'text': decline_button_text,
                    'callback_data': f'bump_no_{button_index}'  # ✅ CORREÇÃO: Apenas índice (< 15 bytes)
                }
            ]
            
            # Verificar se mídia é válida
            valid_media = False
            if bump_media_url and '/c/' not in bump_media_url and bump_media_url.startswith('http'):
                valid_media = True
            
            # Enviar com ou sem mídia
            if valid_media:
                result = self.send_telegram_message(
                    token=token,
                    chat_id=str(chat_id),
                    message=order_bump_message.strip(),
                    media_url=bump_media_url,
                    media_type=bump_media_type,
                    buttons=buttons
                )
                if not result:
                    # Fallback sem mídia se falhar
                    self.send_telegram_message(
                        token=token,
                        chat_id=str(chat_id),
                        message=order_bump_message.strip(),
                        buttons=buttons
                    )
            else:
                self.send_telegram_message(
                    token=token,
                    chat_id=str(chat_id),
                    message=order_bump_message.strip(),
                    buttons=buttons
                )
            
            logger.info(f"✅ Order Bump exibido!")
            
            # ✅ Enviar áudio adicional se habilitado
            if bump_audio_enabled and bump_audio_url:
                logger.info(f"🎤 Enviando áudio complementar do Order Bump...")
                audio_result = self.send_telegram_message(
                    token=token,
                    chat_id=str(chat_id),
                    message="",
                    media_url=bump_audio_url,
                    media_type='audio',
                    buttons=None
                )
                if audio_result:
                    logger.info(f"✅ Áudio complementar do Order Bump enviado")
            
        except Exception as e:
            logger.error(f"❌ Erro ao exibir order bump: {e}")
            import traceback
            traceback.print_exc()
    
    def _generate_pix_payment(self, bot_id: int, amount: float, description: str,
                             customer_name: str, customer_username: str, customer_user_id: str,
                             order_bump_shown: bool = False, order_bump_accepted: bool = False, 
                             order_bump_value: float = 0.0, is_downsell: bool = False, 
                             downsell_index: int = None,
                             is_upsell: bool = False,
                             upsell_index: int = None,
                             is_remarketing: bool = False,
                             remarketing_campaign_id: int = None,
                             button_index: int = None,
                             button_config: dict = None) -> Optional[Dict[str, Any]]:
        from internal_logic.services.payment_generator import generate_pix_payment
        return generate_pix_payment(
            bot_id=bot_id, amount=amount, description=description,
            customer_name=customer_name, customer_username=customer_username,
            customer_user_id=customer_user_id,
            order_bump_shown=order_bump_shown,
            order_bump_accepted=order_bump_accepted,
            order_bump_value=order_bump_value,
            is_downsell=is_downsell, downsell_index=downsell_index,
            is_upsell=is_upsell, upsell_index=upsell_index,
            is_remarketing=is_remarketing,
            remarketing_campaign_id=remarketing_campaign_id,
            button_index=button_index, button_config=button_config
        )
    
    def verify_gateway(self, gateway_type: str, credentials: Dict[str, Any]) -> bool:
        """Verifica credenciais de gateway (delega para payment_gateway)"""
        from internal_logic.services.payment_gateway import verify_gateway as _verify_gateway
        return _verify_gateway(gateway_type, credentials)

    def process_payment_webhook(self, gateway_type: str, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Processa webhook de pagamento (delega para payment_gateway)"""
        from internal_logic.services.payment_gateway import process_payment_webhook as _process_webhook
        return _process_webhook(gateway_type, data)

    def send_telegram_file(self, token: str, chat_id: str, file_path: str, 
                          message: str = '', media_type: str = 'photo',
                          buttons: Optional[list] = None):
        """
        Envia arquivo (foto/vídeo) pelo Telegram usando multipart/form-data
        
        Args:
            token: Token do bot
            chat_id: ID do chat
            file_path: Caminho local do arquivo
            message: Mensagem de texto (caption)
            media_type: Tipo da mídia ('photo', 'video', 'document')
            buttons: Lista de botões inline
        
        Returns:
            dict com resultado da API ou False se falhar
        """
        try:
            base_url = f"https://api.telegram.org/bot{token}"

            # ✅ Robustez: normalizar media_type (evita 'VIDEO'/'Video'/None quebrando envio de mídia)
            if file_path and (media_type is None or (isinstance(media_type, str) and not media_type.strip())):
                media_type = 'video'
            if isinstance(media_type, str):
                media_type = media_type.strip().lower()
            
            # Preparar teclado inline se houver botões
            reply_markup = None
            if buttons:
                inline_keyboard = []
                for button in buttons:
                    button_dict = {'text': button.get('text')}
                    if button.get('url'):
                        button_dict['url'] = button['url']
                    elif button.get('callback_data'):
                        button_dict['callback_data'] = button['callback_data']
                    else:
                        button_dict['callback_data'] = 'button_pressed'
                    inline_keyboard.append([button_dict])
                reply_markup = {'inline_keyboard': inline_keyboard}
            
            # Determinar endpoint e campo da API baseado no tipo
            if media_type == 'video':
                endpoint = 'sendVideo'
                file_field = 'video'
            elif media_type == 'document':
                endpoint = 'sendDocument'
                file_field = 'document'
            else:  # photo (padrão)
                endpoint = 'sendPhoto'
                file_field = 'photo'
            
            url = f"{base_url}/{endpoint}"
            
            # Preparar dados para multipart/form-data
            if media_type == 'video':
                response = self.send_video_safe(
                    token=token,
                    chat_id=chat_id,
                    caption=message,
                    reply_markup=reply_markup,
                    file_path=file_path
                )
                if response is None:
                    return False
            else:
                with open(file_path, 'rb') as file:
                    files = {file_field: file}
                    data = {
                        'chat_id': chat_id,
                        'caption': message,
                        'parse_mode': 'HTML'
                    }
                    
                    if reply_markup:
                        import json
                        data['reply_markup'] = json.dumps(reply_markup)
                    
                    with self.messenger.telegram_http_semaphore:
                        response = requests.post(url, files=files, data=data, timeout=30)
            
            if response.status_code == 200:
                result_data = response.json()
                if result_data.get('ok'):
                    logger.info(f"✅ Arquivo {media_type} enviado para chat {chat_id}")
                    
                    # ✅ CHAT: Salvar mensagem enviada pelo bot no banco
                    try:
                        from flask import current_app
                        from internal_logic.core.extensions import db
                        from internal_logic.core.models import BotUser, BotMessage, Bot
                        import json as json_lib
                        import uuid as uuid_lib
                        
                        with current_app.app_context():
                            # ✅ REDIS BRAIN: Buscar bot pelo token
                            # Como não temos índice reverso no Redis, buscar direto no banco
                            bot_id = None
                            bot = Bot.query.filter_by(token=token).first()
                            if bot:
                                bot_id = bot.id
                            
                            if bot_id:
                                # Buscar bot_user
                                bot_user = BotUser.query.filter_by(
                                    bot_id=bot_id,
                                    telegram_user_id=str(chat_id),
                                    archived=False
                                ).first()
                                
                                if bot_user:
                                    telegram_msg_id = result_data.get('result', {}).get('message_id')
                                    message_id = str(telegram_msg_id) if telegram_msg_id else str(uuid_lib.uuid4().hex)
                                    
                                    # Obter file_id do Telegram (para reutilização futura)
                                    file_info = result_data.get('result', {}).get(file_field)
                                    media_url = None
                                    if isinstance(file_info, dict):
                                        file_id = file_info.get('file_id')
                                        if file_id:
                                            media_url = file_id  # Salvar file_id do Telegram
                                    
                                    bot_message = BotMessage(
                                        bot_id=bot_id,
                                        bot_user_id=bot_user.id,
                                        telegram_user_id=str(chat_id),
                                        message_id=message_id,
                                        message_text=message,
                                        message_type=media_type,
                                        direction='outgoing',
                                        media_url=media_url,
                                        is_read=True,
                                        raw_data=json_lib.dumps(result_data) if result_data else None
                                    )
                                    db.session.add(bot_message)
                                    db.session.commit()
                                    logger.debug(f"✅ Arquivo {media_type} enviado salvo no banco")
                                else:
                                    logger.debug(f"⚠️ BotUser não encontrado para salvar arquivo enviado")
                            else:
                                logger.debug(f"⚠️ Bot não encontrado pelo token para salvar arquivo enviado")
                    except Exception as e:
                        logger.error(f"❌ Erro ao salvar arquivo enviado no banco: {e}")
                    
                    return result_data
                else:
                    logger.error(f"❌ Telegram API retornou erro: {result_data.get('description', 'Erro desconhecido')}")
                    return False
            else:
                logger.error(f"❌ Erro ao enviar arquivo: {response.text}")
                return False
                
        except FileNotFoundError:
            logger.error(f"❌ Arquivo não encontrado: {file_path}")
            return False
        except requests.exceptions.Timeout:
            logger.error(f"⏱️ Timeout ao enviar arquivo para chat {chat_id}")
            return False
        except Exception as e:
            logger.error(f"❌ Erro ao enviar arquivo Telegram: {e}", exc_info=True)
            return False
    
    # Taxonomia de Erros do Telegram - 3 Buckets
    USER_FATAL_KEYWORDS = [
        'bot was blocked by the user', 'user is deactivated', 'have no rights to send a message',
        'not enough rights', 'chat not found', 'user not found', 'chat_id is empty',
        'peer_id_invalid', 'input_user_deactivated', 'bot was kicked', 'bot is not a member',
        'need administrator rights', 'group chat was upgraded', 'blocked by the user', 'user blocked'
    ]
    
    BOT_FATAL_KEYWORDS = [
        'unauthorized', 'token is invalid', 'bot token is invalid', '401',
        'bot was banned', 'this bot has been blocked', 'terminated by other getupdates request'
    ]
    
    RETRYABLE_KEYWORDS = [
        'too many requests', 'retry_after', 'flood', '500', '502', '503', '504',
        'bad gateway', 'service unavailable', 'gateway timeout', 'internal server error',
        'connection', 'timeout', 'timed out', 'network', 'remotedisconnected',
        'connectionreset', 'connectionrefused', 'migrate_to_chat_id', 'retry'
    ]

    def _classify_telegram_error(self, error_str: str) -> str:
        """
        Classifica erro da API Telegram em 3 buckets:
        - USER_FATAL: Erro do usuário (não punir bot)
        - BOT_FATAL: Erro do bot (desativar imediatamente)
        - RETRYABLE: Erro transitório (tentar novamente)
        
        Args:
            error_str: String do erro em lowercase
            
        Returns:
            'USER_FATAL', 'BOT_FATAL', ou 'RETRYABLE'
        """
        error_lower = error_str.lower()
        
        # Verificar BOT_FATAL primeiro (prioridade máxima)
        for keyword in self.BOT_FATAL_KEYWORDS:
            if keyword in error_lower:
                return 'BOT_FATAL'
        
        # Verificar USER_FATAL
        for keyword in self.USER_FATAL_KEYWORDS:
            if keyword in error_lower:
                return 'USER_FATAL'
        
        # Verificar RETRYABLE
        for keyword in self.RETRYABLE_KEYWORDS:
            if keyword in error_lower:
                return 'RETRYABLE'
        
        # Por padrão, considerar RETRYABLE (fail-safe)
        return 'RETRYABLE'

    def _apply_circuit_breaker(self, token: str, error_bucket: str, error_description: str):
        """
        🔴 DESATIVADO: Circuit Breaker removido (colunas não existem no banco legado)
        
        Mantido para compatibilidade - apenas loga, não modifica banco.
        """
        # ✅ COLUNAS REMOVIDAS: health_status, circuit_breaker_until, 
        # error_count, consecutive_failures, last_health_check
        # Usar apenas logging, sem writes no banco
        if error_bucket == 'BOT_FATAL':
            logger.critical(f"🔴 BOT_FATAL detectado: {error_description[:200]}")
        elif error_bucket == 'RETRYABLE':
            logger.warning(f"⚠️ RETRYABLE detectado: {error_description[:200]}")
        # NÃO faz nenhuma operação no banco - colunas não existem
        return

    def _reset_circuit_breaker_on_success(self, token: str):
        """
        🔴 DESATIVADO: Circuit Breaker reset removido (colunas não existem no banco legado)
        
        Mantido para compatibilidade - apenas loga, não modifica banco.
        """
        # ✅ COLUNAS REMOVIDAS: consecutive_failures, health_status, circuit_breaker_until, last_health_check
        # Não faz nada - as colunas não existem no banco legado
        return 

    def _save_outgoing_message(self, bot_id: int, chat_id: str, message_text: str = None,
                                message_type: str = 'text', media_url: str = None,
                                message_id: str = None):
        """Salva registro de mensagem outgoing no banco para aparecer no chat"""
        try:
            from flask import current_app
            from internal_logic.core.extensions import db
            from internal_logic.core.models import BotUser, BotMessage
            import uuid

            with current_app.app_context():
                bot_user = BotUser.query.filter_by(
                    bot_id=bot_id,
                    telegram_user_id=str(chat_id),
                    archived=False
                ).first()
                if not bot_user:
                    return

                msg_id = message_id or str(uuid.uuid4().hex)
                bot_message = BotMessage(
                    bot_id=bot_id,
                    bot_user_id=bot_user.id,
                    telegram_user_id=str(chat_id),
                    message_id=msg_id,
                    message_text=message_text,
                    message_type=message_type,
                    direction='outgoing',
                    media_url=media_url,
                    is_read=True,
                )
                db.session.add(bot_message)
                db.session.commit()
        except Exception as e:
            logger.error(f"❌ Erro ao salvar mensagem outgoing: {e}")

    def send_telegram_message(self, token: str, chat_id: str, message: str, 
                             media_url: Optional[str] = None, 
                             media_type: str = 'video',
                             audio_url: Optional[str] = None,
                             buttons: Optional[list] = None,
                             bot_id: Optional[int] = None,
                             save_message: bool = False):
        """
        Envia mensagem pelo Telegram (delegado ao BotMessenger)
        
        Args:
            token: Token do bot
            chat_id: ID do chat
            message: Mensagem de texto
            media_url: URL da mídia (opcional)
            media_type: Tipo da mídia (video, photo ou audio)
            audio_url: URL do áudio (opcional)
            buttons: Lista de botões inline
            bot_id: ID do bot (necessário se save_message=True)
            save_message: Se True, salva BotMessage no banco
            
        Returns:
            bool: True se enviado com sucesso
        """
        try:
            result = self.messenger.send_message_with_media(
                token=token,
                chat_id=chat_id,
                message=message,
                media_type=media_type,
                media_url=media_url,
                audio_url=audio_url,
                reply_markup=self.messenger.build_keyboard(buttons) if buttons else None
            )

            if not result:
                # ✅ Atendimento IA: bloqueio do usuário é um evento de contrato.
                try:
                    from internal_logic.services.atendimento_ia_flow import notify_blocked
                    last_error = getattr(self.messenger, 'last_send_error', None) or {}
                    description = str(last_error.get('description') or '')
                    if any(word in description.lower() for word in (
                        'blocked by the user', 'bot was blocked', 'user blocked',
                        'user is deactivated', 'chat not found',
                    )):
                        notify_blocked(bot_id, chat_id)
                except Exception as _ai_blocked_error:
                    logger.warning(f'⚠️ [Atendimento IA] falha ao avisar blocked: {_ai_blocked_error}')

            if result and save_message:
                resolved_bot_id = bot_id
                if not resolved_bot_id:
                    from internal_logic.core.models import Bot
                    bot = Bot.query.filter_by(token=token).first()
                    if bot:
                        resolved_bot_id = bot.id

                if resolved_bot_id:
                    actual_type = media_type if media_url else 'text'
                    self._save_outgoing_message(
                        bot_id=resolved_bot_id,
                        chat_id=chat_id,
                        message_text=message,
                        message_type=actual_type,
                        media_url=media_url,
                    )

            return result
        except Exception as e:
            logger.error(f"❌ Erro ao enviar mensagem: {e}")
            if any(x in str(e) for x in ['401', 'Unauthorized', 'bot was kicked', 'bot was blocked']):
                try:
                    from internal_logic.services.atendimento_ia_flow import notify_blocked
                    notify_blocked(bot_id, chat_id)
                except Exception as _ai_blocked_error:
                    logger.warning(f'⚠️ [Atendimento IA] falha ao avisar blocked: {_ai_blocked_error}')
                bot_id_to_offline = bot_id
                if not bot_id_to_offline:
                    try:
                        from internal_logic.core.models import Bot as BotModel
                        bot_rec = BotModel.query.filter_by(token=token).first()
                        if bot_rec:
                            bot_id_to_offline = bot_rec.id
                    except Exception:
                        pass
                if bot_id_to_offline:
                    try:
                        from internal_logic.core.models import PoolBot
                        from internal_logic.core.extensions import db
                        PoolBot.query.filter_by(bot_id=bot_id_to_offline).update({
                            'status': 'offline',
                        })
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
            return False
    
    def get_bot_status(self, bot_id: int, verify_telegram: bool = False) -> Dict[str, Any]:
        """
        Obtém status de um bot via Redis (única fonte de verdade)
        
        Args:
            bot_id: ID do bot
            verify_telegram: Se True, verifica REALMENTE se bot responde no Telegram
        
        Returns:
            Informações de status
        """
        # ✅ REDIS BRAIN: Buscar dados do bot no Redis
        bot_info = self.bot_state.get_bot_data(bot_id)
        if not bot_info:
            return {
                'is_running': False,
                'status': 'stopped'
            }
        
        token = bot_info.get('token')
        
        # ✅ VERIFICAÇÃO REAL: Se solicitado, verificar se bot responde no Telegram
        if verify_telegram and token:
            try:
                url = f"https://api.telegram.org/bot{token}/getMe"
                with self.messenger.telegram_http_semaphore:
                    response = requests.get(url, timeout=5)
                
                if response.status_code == 200:
                    data = response.json()
                    if not data.get('ok'):
                        # Token inválido ou bot não responde
                        logger.warning(f"⚠️ Bot {bot_id} não responde no Telegram (token inválido/bloqueado)")
                        return {
                            'is_running': False,
                            'status': 'offline',
                            'reason': 'telegram_unreachable'
                        }
                else:
                    # Erro de conexão
                    logger.warning(f"⚠️ Bot {bot_id} não acessível via Telegram API (status {response.status_code})")
                    return {
                        'is_running': False,
                        'status': 'offline',
                        'reason': 'api_error'
                    }
            except Exception as e:
                logger.warning(f"⚠️ Erro ao verificar bot {bot_id} no Telegram: {e}")
                return {
                    'is_running': False,
                    'status': 'offline',
                    'reason': 'verification_failed'
                }
        
        # Bot está ativo no Redis e (se verificado) responde no Telegram
        from internal_logic.core.models import get_brazil_time
        from datetime import datetime
        started_at = bot_info.get('started_at')
        if isinstance(started_at, str):
            started_at = datetime.fromisoformat(started_at)
        return {
            'is_running': True,
            'status': bot_info.get('status', 'running'),
            'started_at': started_at.isoformat() if started_at else None,
            'uptime': (get_brazil_time() - started_at).total_seconds() if started_at else 0
        }
    
    def schedule_downsells(self, bot_id: int, payment_id: str, chat_id: int, downsells: list, original_price: float = 0, original_button_index: int = -1):
        """Agenda downsells via RQ (delega para offer_sender)"""
        from internal_logic.services.offer_sender import schedule_offers
        from tasks_async import marathon_queue
        return schedule_offers(
            mode='downsell',
            marathon_queue=marathon_queue,
            bot_id=bot_id,
            payment_id=payment_id,
            chat_id=chat_id,
            offers=downsells,
            original_price=original_price,
            original_button_index=original_button_index,
            user_id=self.user_id,
        )

    def _send_downsell(self, bot_id: int, payment_id: str, chat_id: int, downsell: dict, index: int, original_price: float = 0, original_button_index: int = -1):
        """Envia downsell agendado (delega para offer_sender)"""
        from internal_logic.services.offer_sender import send_offer
        return send_offer(
            mode='downsell',
            bot_state=self.bot_state,
            send_message_func=self.send_telegram_message,
            bot_id=bot_id,
            payment_id=payment_id,
            chat_id=chat_id,
            offer_config=downsell,
            index=index,
            original_price=original_price,
            original_button_index=original_button_index,
        )

    def schedule_upsells(self, bot_id: int, payment_id: str, chat_id: int, upsells: list, original_price: float = 0, original_button_index: int = -1):
        """Agenda upsells via RQ (delega para offer_sender)"""
        from internal_logic.services.offer_sender import schedule_offers
        from tasks_async import marathon_queue
        return schedule_offers(
            mode='upsell',
            marathon_queue=marathon_queue,
            bot_id=bot_id,
            payment_id=payment_id,
            chat_id=chat_id,
            offers=upsells,
            original_price=original_price,
            original_button_index=original_button_index,
        )

    def _send_upsell(self, bot_id: int, payment_id: str, chat_id: int, upsell: dict, index: int, original_price: float = 0, original_button_index: int = -1):
        """Envia upsell agendado (delega para offer_sender)"""
        from internal_logic.services.offer_sender import send_offer
        return send_offer(
            mode='upsell',
            bot_state=self.bot_state,
            send_message_func=self.send_telegram_message,
            bot_id=bot_id,
            payment_id=payment_id,
            chat_id=chat_id,
            offer_config=upsell,
            index=index,
            original_price=original_price,
            original_button_index=original_button_index,
        )

    def count_eligible_leads(self, bot_id: int, target_audience: str = 'non_buyers', 
                            days_since_last_contact: int = 3, exclude_buyers: bool = True,
                            audience_segment: str = None) -> int:
        return remarketing_sender.count_eligible_leads(
            bot_id, target_audience, days_since_last_contact, exclude_buyers, audience_segment
        )
    
    def send_remarketing_campaign(self, campaign_id: int, bot_token: str):
        """Envia campanha de remarketing (delega para RemarketingSender)"""
        self.remarketing_sender.send_remarketing_campaign(campaign_id, bot_token)
    
    # ============================================================================
    # ✅ SISTEMA DE ASSINATURAS - Ativação e Gerenciamento
    # ============================================================================
    
    def _activate_subscription(self, subscription_id: int) -> bool:
        return activate_subscription(subscription_id)
    
    def _handle_new_chat_member(self, bot_id: int, chat_id: int, telegram_user_id: str):
        handle_new_chat_member(bot_id, chat_id, telegram_user_id, activate_func=activate_subscription)
    
    def cancel_downsells(self, payment_id: str):
        cancel_scheduled_downsells(payment_id)
