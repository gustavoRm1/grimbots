"""
Extensions - Instâncias Flask sem aplicação vinculada (Application Factory Pattern)
Todas as extensões são inicializadas aqui sem o app, depois vinculadas via init_app()
"""

import ipaddress
import logging
import os
from urllib.parse import urlsplit

from flask import Flask, request, jsonify
from flask_sqlalchemy import SQLAlchemy
from flask_socketio import SocketIO
from flask_login import LoginManager, current_user
from flask_wtf.csrf import CSRFProtect
from flask_limiter import Limiter

logger = logging.getLogger(__name__)

# ============================================================================
# FIX DNS / IPv6 (Set/2026)
# ============================================================================
# O container LXD não tem rota IPv6 disponível. Quando getaddrinfo retorna
# registros AAAA antes dos A, o urllib3/httpx tenta conectar via IPv6 e fica
# preso em timeout (Lookup timed out / EAI_AGAIN) — sintoma observado em massa
# ao sincronizar webhooks com a API do Telegram. Forçamos preferência IPv4
# (com fallback para o comportamento original quando não houver registro A).
_ipv4_shim_applied = False


def _prefer_ipv4_resolution():
    """
    Aplica shim de resolução DNS preferindo IPv4 (idempotente por processo).

    Seguro: só altera o caminho quando family=AF_UNSPEC (chamadas sem família
    explícita, o padrão de requests/urllib3/httpx). Se não houver registro A,
    mantém o resultado original (não quebra endpoints IPv6-only).
    """
    global _ipv4_shim_applied
    if _ipv4_shim_applied:
        return

    import socket
    _orig_getaddrinfo = socket.getaddrinfo

    def _getaddrinfo_ipv4_first(host, port, family=0, type=0, proto=0, flags=0):
        if family == socket.AF_UNSPEC:
            try:
                ipv4_results = _orig_getaddrinfo(host, port, socket.AF_INET,
                                                 type, proto, flags)
                if ipv4_results:
                    return ipv4_results
            except socket.gaierror:
                pass
        return _orig_getaddrinfo(host, port, family, type, proto, flags)

    socket.getaddrinfo = _getaddrinfo_ipv4_first
    _ipv4_shim_applied = True
    logger.info("🐍 DNS shim ativado (preferência IPv4) — evita Lookup timed out")


# Instâncias vazias — serão inicializadas via init_app() dentro de create_app()
db = SQLAlchemy()
socketio = SocketIO()
login_manager = LoginManager()
csrf = CSRFProtect()


def _limiter_client_key():
    """
    Chave por visitante REAL atrás de proxies (rate limit por IP verdadeiro).

    A cadeia Cloudflare -> NPM -> lxd proxy (L4) faz o gunicorn enxergar sempre
    o mesmo remote_addr; sem essa chave o rate limit vira um balde global
    (200/dia para o site inteiro). Confia em CF-Connecting-IP (setado pelo
    Cloudflare) — o firewall é blindado para só aceitar origin dos ranges
    CF/ponte interna — e valida o valor antes de usar, com fallback.
    """
    cf_ip = (request.headers.get('CF-Connecting-IP') or '').strip()
    if cf_ip:
        try:
            ipaddress.ip_address(cf_ip)
            return cf_ip
        except ValueError:
            pass
    return request.remote_addr or 'unknown'


limiter = Limiter(
    key_func=_limiter_client_key,
    default_limits=["200 per day", "50 per hour"],
    storage_uri=os.environ.get('REDIS_URL', 'redis://localhost:6379/0')
)


@limiter.request_filter
def _skip_limits_for_authenticated():
    """Sessão logada fica fora do limite global.

    default_limits do Flask-Limiter vale POR ENDPOINT, então "50 per hour"
    derrubava polling do painel (ex.: api_verify_bots_status a cada 15s =
    240/hora) e produzia 429 em uso normal. Rotas públicas continuam com os
    limites explícitos (login, registro, /go/<slug>, webhooks, tracking),
    que valem justamente para requisição sem sessão.
    """
    try:
        return bool(current_user and current_user.is_authenticated)
    except Exception:
        return False


# ============================================================================
# GUARDA DE ORIGEM NAS ROTAS CSRF-EXEMPT
# ============================================================================
# 47 rotas usam @csrf.exempt (APIs JSON do painel, webhooks e o beacon de
# tracking) e o .env de produção roda SESSION_COOKIE_SAMESITE=None. Sem
# verificação nenhuma, uma página de terceiro conseguiria disparar escrita
# autenticada cross-site. Navegador SEMPRE envia Origin em POST/PUT/PATCH/
# DELETE cross-site, então comparar Origin/Referer com o host que atendeu
# fecha o buraco sem tocar no front-end (que não manda o header CSRF em
# todas as chamadas).
_ORIGIN_GUARD_METHODS = {'POST', 'PUT', 'PATCH', 'DELETE'}
_ORIGIN_GUARD_SKIP_ENDPOINTS = {
    # Servidor-a-servidor: não têm Origin e já têm verificação própria
    # (assinatura do gateway / secret do bot).
    'webhooks.payment_webhook',
    'telegram_webhooks.telegram_webhook',
    # Reconciliação e rotas de entrega chamadas por servidor/gateway.
    'delivery.delivery_page',
}


def _origin_guard():
    """403 quando a escrita vem de origem diferente do host que atendeu."""
    if request.method not in _ORIGIN_GUARD_METHODS:
        return None
    if request.endpoint in _ORIGIN_GUARD_SKIP_ENDPOINTS:
        return None

    declarada = (request.headers.get('Origin') or request.headers.get('Referer') or '').strip()
    if not declarada:
        # Cliente não-browser (curl, integração interna). Browser sempre
        # declara origem em escrita cross-site, então deixar passar aqui não
        # reabre o CSRF e evita quebrar integração que não manda o header.
        return None

    try:
        origem_host = urlsplit(declarada).hostname or ''
    except ValueError:
        origem_host = ''

    if origem_host in ('', 'null'):
        logger.warning(f"🚫 Escrita com origem inválida ({declarada!r}) em {request.path}")
        return jsonify({'error': 'Origem não permitida'}), 403

    host = (request.host or '').split(':')[0].lower()
    permitidos = {host}
    extra = os.environ.get('CSRF_GUARD_ALLOWED_HOSTS', '')
    permitidos.update(h.strip().lower() for h in extra.split(',') if h.strip())

    if origem_host.lower() not in permitidos:
        logger.warning(
            f"🚫 CSRF cross-site bloqueado: origem={origem_host} host={host} "
            f"rota={request.path} ip={request.remote_addr}"
        )
        return jsonify({'error': 'Origem não permitida'}), 403
    return None


def create_app(skip_sync_thread: bool = False, rq_pool: bool = False):
    """
    Application Factory Pattern — Cria e configura a aplicação Flask
    
    Args:
        skip_sync_thread: Se True, pula a thread de sincronização de webhooks
                          e o agendamento de reconciliações (útil para workers RQ)
        rq_pool: Se True, usa pool_size=5 para workers RQ (vs 25 do Gunicorn)
    """
    # FIX DNS: aplicado aqui para cobrir TODOS os processos que constroem o app
    # (gunicorn, RQ workers, celery, health worker) de forma idempotente.
    _prefer_ipv4_resolution()

    # Mapeamento absoluto da raiz do projeto (dois níveis acima de 'core')
    base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '../..'))
    template_dir = os.path.join(base_dir, 'templates')
    static_dir = os.path.join(base_dir, 'static')
    
    # Inicializa o Flask apontando explicitamente para as pastas front-end da raiz
    app = Flask(__name__, template_folder=template_dir, static_folder=static_dir)

    # 🔥 FIX DEPLOY INTERMITENTE: sem isso, cada worker do gunicorn compila os
    # templates UMA vez e serve da memória para sempre. Um 'git pull' sem
    # restart fazia metade dos requests sair com HTML antigo e metade novo.
    # Com auto-reload, o Jinja checa o mtime do arquivo a cada render.
    app.config['TEMPLATES_AUTO_RELOAD'] = True
    
    # ============================================================================
    # JINJA FILTERS
    # ============================================================================
    import markdown as md_lib
    @app.template_filter('markdown')
    def markdown_filter(text):
        return md_lib.markdown(text, extensions=['fenced_code', 'tables'])
    
    # ============================================================================
    # APLICAR CONFIGURAÇÕES CENTRALIZADAS
    # ============================================================================
    from internal_logic.core.config import Config
    Config.init_app(app, rq_pool=rq_pool)
    
    # ============================================================================
    # INICIALIZAR EXTENSÕES FLASK
    # ============================================================================
    db.init_app(app)
    socketio.init_app(app, message_queue=app.config.get('SOCKETIO_MESSAGE_QUEUE'))
    login_manager.init_app(app)
    csrf.init_app(app)
    app.config['RATELIMIT_HEADERS_ENABLED'] = True
    limiter.init_app(app)
    app.before_request(_origin_guard)
    
    # Configurar login_manager
    login_manager.login_view = 'auth.login'
    login_manager.login_message = 'Por favor, faça login para acessar esta página.'
    login_manager.login_message_category = 'info'
    
    # ============================================================================
    # REGISTRAR BLUEPRINTS
    # ============================================================================
    from internal_logic.blueprints.auth.routes import auth_bp
    from internal_logic.blueprints.dashboard.routes import dashboard_bp
    from internal_logic.blueprints.webhooks.payments import webhooks_bp
    from internal_logic.blueprints.webhooks.telegram import telegram_bp
    from internal_logic.blueprints.admin.routes import admin_bp
    from internal_logic.blueprints.public.routes import public_bp
    from internal_logic.blueprints.delivery.routes import delivery_bp
    from internal_logic.blueprints.remarketing.routes import remarketing_bp
    from internal_logic.blueprints.bots.routes import bots_bp
    from internal_logic.blueprints.api.routes import api_bp
    from internal_logic.blueprints.blog.routes import blog_bp
    
    app.register_blueprint(blog_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(webhooks_bp)
    app.register_blueprint(telegram_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(public_bp)
    app.register_blueprint(delivery_bp)
    app.register_blueprint(remarketing_bp, url_prefix='/remarketing')
    app.register_blueprint(bots_bp, url_prefix='/bots')
    app.register_blueprint(api_bp, url_prefix='/api')
    
    # ============================================================================
    # REGISTRAR BLUEPRINT DE GAMIFICAÇÃO (se disponível)
    # ============================================================================
    try:
        from gamification_api import gamification_bp
        app.register_blueprint(gamification_bp)
    except ImportError:
        pass  # Gamificação é opcional
    
    # ============================================================================
    # ALIAS DE COMPATIBILIDADE PARA ENDPOINTS LEGADOS (url_for antigo)
    # ============================================================================
    # Adicionar ALIAS para manter compatibilidade com url_for legados nos templates
    # Mapeia requisições do nome antigo (monólito) para o novo nome (blueprint.rota)
    app.add_url_rule('/dashboard', endpoint='dashboard', view_func=app.view_functions.get('dashboard.dashboard'))
    app.add_url_rule('/login', endpoint='login', view_func=app.view_functions.get('auth.login'))
    app.add_url_rule('/logout', endpoint='logout', view_func=app.view_functions.get('auth.logout'))
    app.add_url_rule('/register', endpoint='register', view_func=app.view_functions.get('auth.register'))
    
    # Alias adicionais que podem estar no menu base:
    if app.view_functions.get('dashboard.settings'):
        app.add_url_rule('/settings', endpoint='settings', view_func=app.view_functions.get('dashboard.settings'))
    if app.view_functions.get('dashboard.ranking'):
        app.add_url_rule('/ranking', endpoint='ranking', view_func=app.view_functions.get('dashboard.ranking'))
    if app.view_functions.get('dashboard.chat'):
        app.add_url_rule('/chat', endpoint='chat', view_func=app.view_functions.get('dashboard.chat'))
    if app.view_functions.get('dashboard.redirect_pools_page'):
        app.add_url_rule('/redirect-pools', endpoint='redirect_pools_page', view_func=app.view_functions.get('dashboard.redirect_pools_page'))
    
    # Alias para admin
    if app.view_functions.get('admin.admin_dashboard'):
        app.add_url_rule('/admin', endpoint='admin_dashboard', view_func=app.view_functions.get('admin.admin_dashboard'))
    
    # ============================================================================
    # REGISTRAR USER LOADER DO FLASK-LOGIN
    # ============================================================================
    from internal_logic.core.models import User
    
    @login_manager.user_loader
    def load_user(user_id):
        return User.query.get(int(user_id))
    
    # ============================================================================
    # REGISTRAR COMANDOS CLI
    # ============================================================================
    from internal_logic.core.commands import register_commands
    register_commands(app)
    
    # ============================================================================
    # 🔥 CRÍTICO: MOTOR DE AUTO-CURA DE WEBHOOKS (SELF-HEALING ARCHITECTURE)
    # ============================================================================
    # Inicia thread de sincronização de webhooks no boot do servidor.
    # NÃO bloqueia o Gunicorn - roda em background (daemon thread).
    # Garante que todos os bots ativos estejam sempre conectados ao Telegram.
    # ============================================================================
    if not skip_sync_thread:
        from internal_logic.services.webhook_syncer import start_webhook_sync_thread
        start_webhook_sync_thread(app)

    if not skip_sync_thread:
        try:
            from tasks_async import _ensure_periodic_reconciliations_scheduled
            _ensure_periodic_reconciliations_scheduled()
        except Exception as e:
            logger.warning(f"Não foi possível agendar reconciliações periódicas: {e}")
    
    # ============================================================================
    # 🔥 SEGURANÇA: HSTS HEADER (Strict-Transport-Security)
    # ============================================================================
    @app.after_request
    def add_security_headers(response):
        """Adiciona cabeçalhos de segurança em todas as respostas."""
        if app.config.get('SESSION_COOKIE_SECURE', False):
            response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains; preload'
            response.headers['X-Content-Type-Options'] = 'nosniff'
            response.headers['X-Frame-Options'] = 'DENY'
            response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
        return response

    # ============================================================================
    # 🔥 CRÍTICO: TEARDOWN HANDLER PARA LIMPAR TRANSAÇÕES BLOQUEADAS
    # ============================================================================
    @app.teardown_request
    def teardown_request(exception=None):
        """
        Limpa sessão do SQLAlchemy após cada requisição.
        Previne 'InFailedSqlTransaction' quando uma transação anterior falhou.
        """
        if exception:
            db.session.rollback()
        db.session.remove()
    
    return app


def reload_user_bots_config(user_id: int):
    """
    Recarrega configuração dos bots ativos quando gateway muda.
    RESTAURADO: Regra de negócio legada para sincronizar workers com novo gateway.
    """
    try:
        from internal_logic.core.models import Bot
        from bot_manager import BotManager
        
        logger.info(f"🔄 Recarregando configuração dos bots do usuário {user_id}")
        
        # Buscar bots ativos do usuário
        bots = Bot.query.filter_by(user_id=user_id, is_active=True).all()
        
        if not bots:
            logger.info(f"   ℹ️ Nenhum bot ativo para recarregar (user {user_id})")
            return
        
        bot_manager = BotManager()
        
        for bot in bots:
            try:
                # Recarregar configuração do bot (isso atualiza o gateway nas instâncias ativas)
                if hasattr(bot_manager, '_reload_bot_config'):
                    bot_manager._reload_bot_config(bot.id)
                    logger.info(f"   ✅ Bot {bot.id} ({bot.name}) recarregado")
                else:
                    logger.debug(f"   ⚠️ _reload_bot_config não disponível para bot {bot.id}")
            except Exception as bot_error:
                logger.error(f"   ❌ Erro ao recarregar bot {bot.id}: {bot_error}")
        
        logger.info(f"🔄 {len(bots)} bots recarregados para usuário {user_id}")
        
    except Exception as e:
        logger.error(f"❌ Erro ao recarregar bots do usuário {user_id}: {e}")
