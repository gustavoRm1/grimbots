"""
Dashboard Blueprint - Rotas do Painel Principal
================================================
Dashboard e APIs de analytics
"""

from flask import Blueprint, render_template, jsonify, request, redirect, url_for, flash, abort, session, make_response, send_file, current_app
from flask_login import login_required, current_user
from internal_logic.core.extensions import db, csrf, limiter
from internal_logic.core.models import (
    Bot, User, Payment, BotConfig, Gateway, AuditLog, Achievement, UserAchievement, 
    BotUser, BotMessage, RedirectPool, PoolBot, RemarketingCampaign, RemarketingBlacklist, 
    Commission, PushSubscription, NotificationSettings, Subscription, get_brazil_time
)
from sqlalchemy import func, extract, text
from datetime import datetime, timedelta
import logging
import os
import time
import requests

logger = logging.getLogger(__name__)

# Criar Blueprint
dashboard_bp = Blueprint('dashboard', __name__)

# Cache de BotManager por user_id (evita criar BotManager + threads a cada envio de mensagem)
_bot_manager_cache: dict = {}
def _get_bot_manager(user_id: int):
    """Retorna BotManager cacheado para o user_id (lazy singleton por worker)."""
    if user_id not in _bot_manager_cache:
        from bot_manager import BotManager
        _bot_manager_cache[user_id] = BotManager(socketio=None, scheduler=None, user_id=user_id)
    return _bot_manager_cache[user_id]


# get_brazil_time é importado do models (linha 13)


def _redis_tracking_pool_id(tracking_token):
    """Fallback: lê pool_id do payload tracking:{token} no Redis."""
    if not tracking_token:
        return None
    try:
        import json
        from internal_logic.core.redis_manager import get_redis_connection
        raw = get_redis_connection(decode_responses=True).get(f"tracking:{tracking_token}")
        if raw:
            return json.loads(raw).get('pool_id')
    except Exception:
        logger.warning(f"Erro ao ler tracking:{tracking_token} do Redis (fallback pool)")
    return None


def _payment_pool(payment, pools_by_id, pools_by_pixel):
    """Resolve pool de origem: pool_id -> campaign_code -> meta_pixel_id -> Redis -> None."""
    pool = pools_by_id.get(payment.pool_id)
    if not pool and payment.campaign_code:
        pool = pools_by_pixel.get(str(payment.campaign_code).strip())
    if not pool and payment.meta_pixel_id:
        pool = pools_by_pixel.get(str(payment.meta_pixel_id).strip())
    if not pool:
        pool = pools_by_id.get(_redis_tracking_pool_id(payment.tracking_token))
    return pool


def _payment_telegram_user_id(payment):
    """Normaliza customer_user_id para a string sigla telegram_user_id (varchar no banco)."""
    raw = payment.customer_user_id
    if not raw:
        return None
    tg = str(raw)
    if tg.startswith('user_'):
        tg = tg.replace('user_', '')
    if tg.isdigit():
        return tg
    return None


@dashboard_bp.route('/dashboard')
@login_required
def dashboard():
    """Dashboard principal com modo simples/avançado - Analytics V2.0"""
    from sqlalchemy import func
    from internal_logic.core.models import BotUser
    
    # Obter modo (simples ou avançado)
    mode = request.args.get('mode', 'advanced')
    
    # Buscar TODOS os bots do usuário (para cálculos de estatísticas)
    all_bots = Bot.query.filter_by(user_id=current_user.id).limit(200).all()
    bot_ids = [b.id for b in all_bots] if all_bots else []
    active_bots_only = [b for b in all_bots if b.is_active]
    
    # Períodos de tempo - TIMEZONE CORRIGIDO
    import pytz
    brasilia_tz = pytz.timezone('America/Sao_Paulo')
    utc_tz = pytz.UTC
    agora_br = datetime.now(brasilia_tz)
    today_start = agora_br.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(utc_tz).replace(tzinfo=None)
    month_start = agora_br.replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(utc_tz).replace(tzinfo=None)
    
    # Estatísticas básicas (calculadas com TODOS os bots)
    total_bots = len(all_bots)
    active_bots = sum(1 for b in all_bots if b.is_active)
    running_bots = sum(1 for b in all_bots if b.is_running)
    
    # ══════════════════════════════════════════════════════════════════
    # ESTATÍSTICAS GLOBAIS (combinadas em 2 queries)
    # ══════════════════════════════════════════════════════════════════
    if bot_ids:
        # Query 1: BotUser — total_users + total_clicks (1 round-trip)
        user_row = db.session.query(
            func.count(func.distinct(BotUser.telegram_user_id)).label('total_users'),
            func.count(BotUser.id).label('total_clicks'),
        ).filter(BotUser.bot_id.in_(bot_ids), BotUser.archived == False).first()
        total_users = user_row.total_users or 0
        total_clicks = user_row.total_clicks or 0

        # Query 2: Payment — total_sales + total_revenue + pending_sales (1 round-trip)
        pay_row = db.session.query(
            func.count(Payment.id).filter(Payment.status == 'paid').label('total_sales'),
            func.coalesce(func.sum(Payment.amount).filter(Payment.status == 'paid'), 0).label('total_revenue'),
            func.count(Payment.id).filter(Payment.status == 'pending').label('pending_sales'),
        ).filter(Payment.bot_id.in_(bot_ids)).first()
        total_sales = pay_row.total_sales or 0
        total_revenue = float(pay_row.total_revenue or 0)
        pending_sales = pay_row.pending_sales or 0
    else:
        total_users = total_clicks = total_sales = pending_sales = 0
        total_revenue = 0.0
    
    total_purchases = total_sales
    conversion_rate = (total_purchases / total_clicks * 100) if total_clicks > 0 else 0
    streak = current_user.current_streak or 0
    
    # ══════════════════════════════════════════════════════════════════
    # V2.0 METRICS — HOJE E MÊS (combinados em 3 queries)
    # ══════════════════════════════════════════════════════════════════
    if bot_ids:
        # Garantir que bot_ids está na mão (não é lazy)
        bot_ids_list = list(bot_ids) if not isinstance(bot_ids, list) else bot_ids

        # Query 1: Payment — today + month stats em UMA query
        period_row = db.session.query(
            # Hoje
            func.count(Payment.id).filter(
                Payment.status == 'paid', Payment.created_at >= today_start
            ).label('today_sales'),
            func.coalesce(func.sum(Payment.amount).filter(
                Payment.status == 'paid', Payment.created_at >= today_start
            ), 0).label('today_revenue'),
            func.count(Payment.id).filter(
                Payment.status.in_(['pending', 'waiting_payment', 'processing']),
                Payment.created_at >= today_start
            ).label('today_pending'),
            # Mês
            func.count(Payment.id).filter(
                Payment.status == 'paid', Payment.created_at >= month_start
            ).label('month_sales'),
            func.coalesce(func.sum(Payment.amount).filter(
                Payment.status == 'paid', Payment.created_at >= month_start
            ), 0).label('month_revenue'),
            func.count(Payment.id).filter(
                Payment.status == 'pending', Payment.created_at >= month_start
            ).label('month_pending'),
        ).filter(Payment.bot_id.in_(bot_ids_list)).first()

        today_sales = period_row.today_sales or 0
        today_revenue = float(period_row.today_revenue or 0)
        today_pending_sales = period_row.today_pending or 0
        month_sales = period_row.month_sales or 0
        month_revenue = float(period_row.month_revenue or 0)
        month_pending_sales = period_row.month_pending or 0

        # Query 2: BotUser — leads hoje (1 round-trip)
        today_users = db.session.query(
            func.count(func.distinct(BotUser.telegram_user_id))
        ).filter(
            BotUser.bot_id.in_(bot_ids_list),
            BotUser.archived == False,
            BotUser.first_interaction >= today_start
        ).scalar() or 0

        # Query 3: BotUser — leads mês (1 round-trip)
        month_users = db.session.query(
            func.count(func.distinct(BotUser.telegram_user_id))
        ).filter(
            BotUser.bot_id.in_(bot_ids_list),
            BotUser.archived == False,
            BotUser.first_interaction >= month_start
        ).scalar() or 0
    else:
        today_sales = today_revenue = month_sales = month_revenue = 0
        today_pending_sales = month_pending_sales = 0
        today_users = month_users = 0
    
    # ============================================================================
    # MONTAR DICIONÁRIO STATS V2.0
    # ============================================================================
    stats = {
        # Métricas básicas
        'total_bots': total_bots,
        'active_bots': active_bots,
        'running_bots': running_bots,
        'total_users': total_users,
        'total_sales': total_sales,
        'total_revenue': float(total_revenue),
        'pending_sales': pending_sales,
        'conversion_rate': round(conversion_rate, 2),
        'streak': streak,
        
        # Permissões e comissões
        'can_add_bot': getattr(current_user, 'can_add_bot', lambda: True)() if hasattr(current_user, 'can_add_bot') else True,
        'commission_percentage': getattr(current_user, 'commission_percentage', 2.0),
        'commission_balance': current_user.get_commission_balance() if hasattr(current_user, 'get_commission_balance') else 0,
        'total_commission_owed': getattr(current_user, 'total_commission_owed', 0),
        'total_commission_paid': getattr(current_user, 'total_commission_paid', 0),
        
        # ✅ V2.0 METRICS OBRIGATÓRIAS
        'today_sales': today_sales,
        'today_revenue': float(today_revenue),
        'month_sales': month_sales,
        'month_revenue': float(month_revenue),
        'today_pending_sales': today_pending_sales,
        'month_pending_sales': month_pending_sales,
        'today_users': today_users,
        'month_users': month_users
    }
    
    # ============================================================================
    # DADOS PARA O TEMPLATE (SERIALIZÁVEIS)
    # ============================================================================
    
    # Buscar pagamentos recentes
    if bot_ids:
        recent_payments = db.session.query(Payment, Bot).join(
            Bot, Payment.bot_id == Bot.id
        ).filter(
            Payment.bot_id.in_(bot_ids)
        ).order_by(Payment.id.desc()).limit(20).all()
    else:
        recent_payments = []
    
    # Mapear bots ATIVOS para dict serializável - V3: Batch GROUP BY
    # ✅ PERFORMANCE: 2 queries batch em vez de 4 queries por bot
    active_bot_ids = [b.id for b in active_bots_only]
    if active_bot_ids:
        # Batch 1: leads por bot (1 query)
        user_count_rows = db.session.query(
            BotUser.bot_id,
            func.count(func.distinct(BotUser.telegram_user_id)).label('total_users')
        ).filter(
            BotUser.bot_id.in_(active_bot_ids),
            BotUser.archived == False
        ).group_by(BotUser.bot_id).all()
        user_count_map = {row.bot_id: row.total_users for row in user_count_rows}

        # Batch 2: stats de pagamento por bot (1 query)
        payment_stats_rows = db.session.query(
            Payment.bot_id,
            func.count(Payment.id).filter(Payment.status == 'paid').label('total_sales'),
            func.coalesce(func.sum(Payment.amount).filter(Payment.status == 'paid'), 0).label('total_revenue'),
            func.count(Payment.id).filter(Payment.status == 'pending').label('pending_sales')
        ).filter(
            Payment.bot_id.in_(active_bot_ids)
        ).group_by(Payment.bot_id).all()
        pay_stats_map = {row.bot_id: row for row in payment_stats_rows}
    else:
        user_count_map = {}
        pay_stats_map = {}

    bots_list = []
    for b in active_bots_only:
        s = pay_stats_map.get(b.id)
        bots_list.append({
            'id': b.id,
            'name': b.name,
            'username': getattr(b, 'username', ''),
            'is_running': getattr(b, 'is_running', False),
            'is_active': getattr(b, 'is_active', True),
            'total_users': user_count_map.get(b.id, 0),
            'total_sales': s.total_sales if s else 0,
            'total_revenue': float(s.total_revenue) if s else 0.0,
            'pending_sales': s.pending_sales if s else 0,
            'created_at': b.created_at.isoformat() if b.created_at else None
        })
    
    # Mapear pagamentos para dict serializável
    payments_list = []
    for payment, bot in recent_payments:
        payments_list.append({
            'id': payment.id,
            'customer_name': payment.customer_name,
            'product_name': payment.product_name,
            'amount': float(payment.amount),
            'status': payment.status,
            'created_at': payment.created_at.isoformat() if payment.created_at else None,
            'bot_id': bot.id,
            'bot_name': bot.name,
            'bot_username': getattr(bot, 'username', '')
        })
    
    return render_template(
        'dashboard.html',
        mode=mode,
        stats=stats,
        bots=bots_list,
        recent_payments=payments_list,
        user=current_user
    )


@dashboard_bp.route('/api/dashboard/stats')
@login_required
def api_dashboard_stats():
    """API para estatísticas do dashboard (usado pelo JavaScript) - ARQUITETURA LEGADA BLINDADA"""
    from sqlalchemy import func
    from internal_logic.core.models import BotUser, Bot, Payment
    import pytz
    from datetime import datetime
    
    try:
        # 1. TIMEZONE BLINDADO (BR -> UTC)
        brasilia_tz = pytz.timezone('America/Sao_Paulo')
        utc_tz = pytz.UTC
        agora_br = datetime.now(brasilia_tz)
        inicio_hoje_utc = agora_br.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(utc_tz).replace(tzinfo=None)
        
        # 2. EXTRAÇÃO DE BOT_IDS (À prova de falha de JOIN)
        user_bots = Bot.query.filter_by(user_id=current_user.id).limit(200).all()
        bot_ids = [bot.id for bot in user_bots]

        if not bot_ids:
            today_users = today_sales = today_pending_sales = 0
            today_revenue = 0.0
        else:
            # 3. LEADS HOJE (DISTINCT + IN_)
            today_users = db.session.query(func.count(func.distinct(BotUser.telegram_user_id))).filter(
                BotUser.bot_id.in_(bot_ids),
                BotUser.archived == False,
                BotUser.first_interaction >= inicio_hoje_utc
            ).scalar() or 0

            # 4. VENDAS PENDENTES HOJE
            today_pending_sales = db.session.query(func.count(Payment.id)).filter(
                Payment.bot_id.in_(bot_ids),
                Payment.created_at >= inicio_hoje_utc,
                Payment.status.in_(['pending', 'waiting_payment', 'processing'])
            ).scalar() or 0

            # 5. VENDAS PAGAS HOJE
            today_sales = db.session.query(func.count(Payment.id)).filter(
                Payment.bot_id.in_(bot_ids),
                Payment.created_at >= inicio_hoje_utc,
                Payment.status == 'paid'
            ).scalar() or 0

            # 6. RECEITA HOJE
            today_revenue = db.session.query(func.sum(Payment.amount)).filter(
                Payment.bot_id.in_(bot_ids),
                Payment.created_at >= inicio_hoje_utc,
                Payment.status == 'paid'
            ).scalar() or 0.0
        
        # Query única para métricas totais (tudo em uma query só!)
        totals_query = text("""
            SELECT 
                (SELECT COALESCE(SUM(p.amount), 0)
                 FROM payments p
                 INNER JOIN bots b ON p.bot_id = b.id
                 WHERE b.user_id = :user_id AND p.status = 'paid') as total_revenue,
                
                (SELECT COUNT(p.id)
                 FROM payments p
                 INNER JOIN bots b ON p.bot_id = b.id
                 WHERE b.user_id = :user_id AND p.status = 'paid') as total_sales,
                
                (SELECT COUNT(DISTINCT bu.telegram_user_id)
                 FROM bot_users bu
                 INNER JOIN bots b ON bu.bot_id = b.id
                 WHERE b.user_id = :user_id AND bu.archived = 0) as total_leads,
                
                (SELECT COUNT(*) FROM bots WHERE user_id = :user_id AND is_active = 1) as active_bots,
                
                (SELECT COUNT(*) FROM bots WHERE user_id = :user_id) as total_bots
        """)
        
        totals_result = db.session.execute(
            totals_query,
            {"user_id": current_user.id}
        ).first()
        
        total_revenue = float(totals_result.total_revenue or 0.0)
        total_sales = totals_result.total_sales or 0
        total_leads = totals_result.total_leads or 0
        active_bots = totals_result.active_bots or 0
        total_bots = totals_result.total_bots or 0
        
        conversion_rate = (total_sales / total_leads * 100) if total_leads > 0 else 0.0
        
        # ============================================================================
        # RETORNO OTIMIZADO (Contrato Legado mantido)
        # ============================================================================
        return jsonify({
            'today_sales': today_sales,
            'today_revenue': today_revenue,
            'today_users': today_users,  # <--- CORREÇÃO: Variável correta
            'total_revenue': total_revenue,
            'conversion_rate': round(conversion_rate, 2),
            'active_bots': active_bots,
            'total_bots': total_bots
        })
        
    except Exception as e:
        logger.error(f"[DASHBOARD API] Erro: {e}")
        import traceback
        logger.error(traceback.format_exc())
        
        # Retornar zeros ao invés de 500 para não quebrar o frontend
        return jsonify({
            'today_sales': 0,
            'today_revenue': 0.0,
            'today_users': 0,
            'total_revenue': 0.0,
            'conversion_rate': 0.0,
            'active_bots': 0,
            'total_bots': 0
        }), 200  # Retorna 200 para o JS processar os zeros


@dashboard_bp.route('/api/dashboard/sales-chart')
@login_required
def api_sales_chart():
    """API para gráfico de vendas dos últimos 7 dias - ARQUITETURA LEGADA RESTAURADA"""
    from sqlalchemy import func
    from datetime import timedelta
    
    try:
        period = int(request.args.get('period', 7))
        period = max(1, min(period, 365))
        
        start_date = get_brazil_time() - timedelta(days=period)
        
        # IDs dos bots do usuário
        user_bots = Bot.query.filter_by(user_id=current_user.id).limit(200).all()
        user_bot_ids = [b.id for b in user_bots]
        
        if not user_bot_ids:
            result = []
            for i in range(period):
                date = (get_brazil_time() - timedelta(days=(period - 1 - i))).date()
                result.append({
                    'date': date.strftime('%d/%m'),
                    'sales': 0,
                    'revenue': 0.0
                })
            return jsonify(result)
        
        # Query para vendas por dia
        sales_by_day = db.session.query(
            func.date(Payment.created_at).label('date'),
            func.count(Payment.id).label('sales'),
            func.sum(Payment.amount).label('revenue')
        ).filter(
            Payment.bot_id.in_(user_bot_ids),
            Payment.created_at >= start_date,
            Payment.status == 'paid'
        ).group_by(func.date(Payment.created_at))\
         .order_by(func.date(Payment.created_at))\
         .all()
        
        # Preencher dias sem vendas (do mais antigo ao mais recente)
        result = []
        for i in range(period):
            date = (get_brazil_time() - timedelta(days=(period - 1 - i))).date()
            day_data = next((s for s in sales_by_day if str(s.date) == str(date)), None)
            result.append({
                'date': date.strftime('%d/%m'),
                'sales': day_data.sales if day_data else 0,
                'revenue': float(day_data.revenue) if day_data and day_data.revenue is not None else 0.0
            })
        
        # Totais do período para os cards
        pending = db.session.query(func.count(Payment.id)).filter(
            Payment.bot_id.in_(user_bot_ids),
            Payment.created_at >= start_date,
            Payment.status == 'pending'
        ).scalar() or 0
        
        users_period = db.session.query(func.count(func.distinct(BotUser.telegram_user_id))).filter(
            BotUser.bot_id.in_(user_bot_ids),
            BotUser.first_interaction >= start_date
        ).scalar() or 0
        
        return jsonify({
            'days': result,
            'period_users': users_period,
            'period_pending': pending
        })
        
    except Exception as e:
        logger.error(f"Erro no gráfico de vendas: {e}")
        return jsonify([]), 500


@dashboard_bp.route('/api/dashboard/analytics')
@login_required
def api_dashboard_analytics():
    """API para métricas avançadas e analytics"""
    from sqlalchemy import func, extract, text
    from datetime import datetime, timedelta
    from internal_logic.core.models import BotUser, Commission
    
    # IDs dos bots do usuário
    user_bots = Bot.query.filter_by(user_id=current_user.id).limit(200).all()
    user_bot_ids = [b.id for b in user_bots]
    
    if not user_bot_ids:
        return jsonify({
            'conversion_rate': 0,
            'avg_ticket': 0,
            'order_bump_stats': {},
            'downsell_stats': {},
            'peak_hours': [],
            'commission_data': {}
        })
    
    # 1. CLICKS (BotUser) e HOJE (timezone)
    total_clicks = BotUser.query.filter(BotUser.bot_id.in_(user_bot_ids)).count()
    
    import pytz
    brasilia_tz = pytz.timezone('America/Sao_Paulo')
    utc_tz = pytz.UTC
    agora_br = datetime.now(brasilia_tz)
    inicio_hoje_br = agora_br.replace(hour=0, minute=0, second=0, microsecond=0)
    inicio_hoje_utc = inicio_hoje_br.astimezone(utc_tz).replace(tzinfo=None)
    
    # 2. TUDO em UMA query de Payment (6 métricas de uma vez)
    pay_row = db.session.query(
        func.count(Payment.id).filter(Payment.status == 'paid').label('total_purchases'),
        func.coalesce(func.sum(Payment.amount).filter(Payment.status == 'paid'), 0).label('total_revenue'),
        func.count(Payment.id).filter(Payment.status == 'paid', Payment.created_at >= inicio_hoje_utc).label('today_sales'),
        func.count(Payment.id).filter(Payment.order_bump_shown == True).label('ob_shown'),
        func.count(Payment.id).filter(Payment.order_bump_accepted == True).label('ob_accepted'),
        func.coalesce(func.sum(Payment.order_bump_value).filter(Payment.order_bump_accepted == True, Payment.status == 'paid'), 0).label('ob_revenue'),
        func.count(Payment.id).filter(Payment.is_downsell == True).label('ds_sent'),
        func.count(Payment.id).filter(Payment.is_downsell == True, Payment.status == 'paid').label('ds_paid'),
        func.coalesce(func.sum(Payment.amount).filter(Payment.is_downsell == True, Payment.status == 'paid'), 0).label('ds_revenue'),
    ).filter(Payment.bot_id.in_(user_bot_ids)).first()
    
    total_purchases = pay_row.total_purchases or 0
    total_revenue = float(pay_row.total_revenue or 0)
    today_sales = pay_row.today_sales or 0
    order_bump_shown_count = pay_row.ob_shown or 0
    order_bump_accepted_count = pay_row.ob_accepted or 0
    order_bump_revenue = float(pay_row.ob_revenue or 0)
    downsell_sent_count = pay_row.ds_sent or 0
    downsell_paid_count = pay_row.ds_paid or 0
    downsell_revenue = float(pay_row.ds_revenue or 0)
    
    conversion_rate = (total_purchases / total_clicks * 100) if total_clicks > 0 else 0
    avg_ticket = (total_revenue / total_purchases) if total_purchases > 0 else 0
    order_bump_acceptance_rate = (order_bump_accepted_count / order_bump_shown_count * 100) if order_bump_shown_count > 0 else 0
    downsell_conversion_rate = (downsell_paid_count / downsell_sent_count * 100) if downsell_sent_count > 0 else 0
    
    # 3. HORÁRIOS DE PICO (vendas por hora) — query separada (GROUP BY)
    peak_hours_data = db.session.query(
        extract('hour', Payment.created_at).label('hour'),
        func.count(Payment.id).label('sales')
    ).filter(
        Payment.bot_id.in_(user_bot_ids),
        Payment.status == 'paid'
    ).group_by(extract('hour', Payment.created_at))\
     .order_by(extract('hour', Payment.created_at))\
     .all()
    
    peak_hours = [
        {'hour': int(h.hour), 'sales': h.sales}
        for h in peak_hours_data
    ]
    
    # 6. DADOS DE COMISSÕES
    commission_data = {
        'total_commissions': 0,
        'paid_commissions': 0,
        'pending_commissions': 0
    }
    
    return jsonify({
        'conversion_rate': round(conversion_rate, 2),
        'avg_ticket': round(avg_ticket, 2),
        'today_sales': today_sales,
        'order_bump_stats': {
            'shown': order_bump_shown_count,
            'accepted': order_bump_accepted_count,
            'rate': round(order_bump_acceptance_rate, 2),
            'revenue': float(order_bump_revenue)
        },
        'downsell_stats': {
            'sent': downsell_sent_count,
            'paid': downsell_paid_count,
            'rate': round(downsell_conversion_rate, 2),
            'revenue': float(downsell_revenue)
        },
        'peak_hours': peak_hours,
        'commission_data': commission_data
    })


# ============================================================================
# RANKING ROUTES
# ============================================================================

@dashboard_bp.route('/ranking')
@login_required
def ranking():
    """Página de ranking de vendedores - Gamificação V2.0 (MENSAL)"""
    from internal_logic.core.models import User, Achievement, UserAchievement, Payment, Bot
    from sqlalchemy import func
    from datetime import datetime
    
    # 🗓️ Cálculo do período mensal (timezone Brasília)
    import pytz
    brasilia_tz = pytz.timezone('America/Sao_Paulo')
    now = datetime.now(brasilia_tz)
    first_day_of_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    
    # 📅 Período do ranking (default: monthly para o novo motor mensal)
    period = request.args.get('period', 'monthly')
    
    # ============================================================================
    # 🔥 QUERY MENSAL - Faturamento do MÊS ATUAL (não total histórico)
    # ============================================================================
    # Subquery: SUM de pagamentos 'paid' do mês atual por usuário
    monthly_revenue_subq = db.session.query(
        Bot.user_id.label('user_id'),
        func.sum(Payment.amount).label('monthly_revenue'),
        func.count(Payment.id).label('monthly_sales')
    ).join(
        Payment, Payment.bot_id == Bot.id
    ).filter(
        Payment.status == 'paid',
        Payment.created_at >= first_day_of_month
    ).group_by(
        Bot.user_id
    ).subquery()
    
    # Query principal: JOIN com User + filtros de admin e faturamento > 0
    top_sellers = db.session.query(
        User.id,
        User.username,
        User.full_name,
        User.ranking_display_name,
        User.commission_percentage,
        User.total_revenue,  # Mantido para placas/conquistas (histórico)
        User.total_sales,    # Mantido para placas/conquistas (histórico)
        func.coalesce(monthly_revenue_subq.c.monthly_revenue, 0).label('monthly_revenue'),
        func.coalesce(monthly_revenue_subq.c.monthly_sales, 0).label('monthly_sales')
    ).outerjoin(
        monthly_revenue_subq, monthly_revenue_subq.c.user_id == User.id
    ).filter(
        User.is_active == True,
        User.is_admin == False,  # 🚫 EXCLUI ADMINISTRADORES
        User.is_banned == False,   # 🚫 EXCLUI BANIDOS
        monthly_revenue_subq.c.monthly_revenue > 0  # 🚫 Apenas quem vendeu no mês
    ).order_by(
        monthly_revenue_subq.c.monthly_revenue.desc().nullslast()
    ).limit(100).all()
    
    # ============================================================================
    # 🏆 CONSTRUÇÃO DO RANKING DATA - Baseado no FATURAMENTO MENSAL
    # ============================================================================
    ranking_data = []
    premium_rates = {1: 1.0, 2: 1.3, 3: 1.5}  # Taxas premium por posição (MENSAL)
    
    for idx, seller in enumerate(top_sellers):
        position = idx + 1
        # Premium é baseado na POSIÇÃO MENSAL (Top 3 do mês)
        is_premium = position <= 3
        premium_rate = premium_rates.get(position) if position <= 3 else None
        has_premium_rate = (seller.commission_percentage or 2.0) < 2.0
        
        # Faturamento mensal para ranking, total para placas
        monthly_revenue = float(seller.monthly_revenue or 0)
        total_revenue_hist = float(seller.total_revenue or 0)
        
        ranking_data.append({
            'position': position,
            'user': seller,
            'user_id': seller.id,
            'display_name': seller.ranking_display_name or seller.full_name or seller.username or f'usuario{seller.id}',
            'name': seller.ranking_display_name or seller.full_name or seller.username,
            'username': seller.username,
            'avatar': {
                'gradient': 'background: linear-gradient(135deg, #1a1a2e 0%, #16213e 100%)',
                'logo_path': f'img/logotop{position}.png' if position <= 3 else 'img/logo.png'
            },
            'is_premium': is_premium,  # 🏆 Baseado na posição MENSAL
            'premium_rate': premium_rate,  # 🏆 Taxa pela posição MENSAL
            'current_rate': seller.commission_percentage or 2.0,
            'has_premium_rate': has_premium_rate,
            'is_current_user': seller.id == current_user.id,
            'revenue': monthly_revenue,  # 💰 Faturamento do MÊS (para ranking)
            'total_revenue': total_revenue_hist,  # 💰 Faturamento HISTÓRICO (para placas)
            'sales': int(seller.monthly_sales or 0),  # 📦 Vendas do MÊS
            'total_sales': seller.total_sales or 0,  # 📦 Vendas TOTAIS (histórico)
            'streak': getattr(seller, 'current_streak', 0)
        })
    
    # Calcular posição do usuário atual (baseado no MÊS)
    my_position_number = None
    for idx, seller in enumerate(top_sellers):
        if seller.id == current_user.id:
            my_position_number = idx + 1
            break
    
    # Se não está no top 100, buscar posição separadamente (baseada no mês)
    if my_position_number is None:
        my_monthly_revenue = db.session.query(
            func.coalesce(func.sum(Payment.amount), 0)
        ).join(Bot, Payment.bot_id == Bot.id).filter(
            Bot.user_id == current_user.id,
            Payment.status == 'paid',
            Payment.created_at >= first_day_of_month
        ).scalar() or 0
        
        if my_monthly_revenue > 0:
            my_position_number = db.session.query(
                func.count(db.distinct(Bot.user_id))
            ).join(Payment).filter(
                Payment.status == 'paid',
                Payment.created_at >= first_day_of_month,
                Payment.amount > my_monthly_revenue
            ).scalar() or 0
            my_position_number += 1
        else:
            my_position_number = None  # Sem vendas no mês = sem posição
    
    # Próximo usuário acima no ranking (quanto falta para subir)
    next_user = None
    if my_position_number and my_position_number > 1:
        next_seller = top_sellers[my_position_number - 2]  # -2 porque índice começa em 0
        my_monthly = next(s['revenue'] for s in ranking_data if s['user_id'] == current_user.id)
        next_user = {
            'position': my_position_number - 1,
            'name': next_seller.ranking_display_name or next_seller.username,
            'revenue': float(next_seller.monthly_revenue or 0),
            'gap': float(next_seller.monthly_revenue or 0) - my_monthly
        }
    
    # Total de receita do usuário
    total_revenue_float = float(current_user.total_revenue or 0)
    
    # Verificar se deve mostrar modal de nome (se ainda não definiu)
    show_name_modal = not current_user.ranking_display_name
    
    # Buscar conquistas do usuário (com joinedload para evitar N+1)
    user_achievements = UserAchievement.query.filter_by(
        user_id=current_user.id
    ).all()
    
    achievement_ids = [ua.achievement_id for ua in user_achievements]
    achievements_map = {}
    if achievement_ids:
        for ach in Achievement.query.filter(Achievement.id.in_(achievement_ids)).all():
            achievements_map[ach.id] = ach
    
    my_achievements = []
    for ua in user_achievements:
        achievement = achievements_map.get(ua.achievement_id)
        if achievement:
            my_achievements.append({
                'id': achievement.id,
                'name': achievement.name,
                'description': achievement.description,
                'icon': achievement.icon or 'fa-trophy',
                'unlocked_at': ua.unlocked_at.isoformat() if ua.unlocked_at else None
            })
    
    # Buscar todas as conquistas disponíveis
    all_achievements = Achievement.query.all()
    achievements_data = []
    categories = {}
    
    for achievement in all_achievements:
        is_unlocked = any(ua.achievement_id == achievement.id for ua in user_achievements)
        ach_data = {
            'id': achievement.id,
            'name': achievement.name,
            'description': achievement.description,
            'icon': achievement.icon or 'fa-trophy',
            'category': getattr(achievement, 'requirement_type', 'Geral'),
            'points': achievement.points or 0,
            'is_unlocked': is_unlocked
        }
        achievements_data.append(ach_data)
        
        # Agrupar por categoria
        cat = getattr(achievement, 'requirement_type', 'Geral')
        if cat not in categories:
            categories[cat] = []
        categories[cat].append(ach_data)
    
    # Prêmios por receita (milestones) - CONTRATO BLINDADO COM O FRONTEND
    # 🖼️ ATENÇÃO: Usar apenas imagens que existem em static/img/
    # Arquivos existentes: premio_50k.png, premio_100k.png, premio_250k.png, premio_500k.png, premio_1m.png
    revenue_awards = [
        {
            'threshold': 50000, 
            'name': 'Vendedor Ouro', 
            'image': 'premio_50k.png',  # 🖼️ Imagem existente em static/img/
            'is_unlocked': total_revenue_float >= 50000,
            'progress': min(100.0, (total_revenue_float / 50000) * 100) if total_revenue_float < 50000 else 100.0,
            'remaining': max(0, 50000 - total_revenue_float),
            'current_revenue': total_revenue_float
        },
        {
            'threshold': 100000, 
            'name': 'Vendedor Diamante', 
            'image': 'premio_100k.png',
            'is_unlocked': total_revenue_float >= 100000,
            'progress': min(100.0, (total_revenue_float / 100000) * 100) if total_revenue_float < 100000 else 100.0,
            'remaining': max(0, 100000 - total_revenue_float),
            'current_revenue': total_revenue_float
        },
        {
            'threshold': 250000, 
            'name': 'Vendedor Elite', 
            'image': 'premio_250k.png',
            'is_unlocked': total_revenue_float >= 250000,
            'progress': min(100.0, (total_revenue_float / 250000) * 100) if total_revenue_float < 250000 else 100.0,
            'remaining': max(0, 250000 - total_revenue_float),
            'current_revenue': total_revenue_float
        },
        {
            'threshold': 500000, 
            'name': 'Mestre das Vendas', 
            'image': 'premio_500k.png',
            'is_unlocked': total_revenue_float >= 500000,
            'progress': min(100.0, (total_revenue_float / 500000) * 100) if total_revenue_float < 500000 else 100.0,
            'remaining': max(0, 500000 - total_revenue_float),
            'current_revenue': total_revenue_float
        },
        {
            'threshold': 1000000, 
            'name': 'Lenda do Faturamento', 
            'image': 'premio_1m.png',
            'is_unlocked': total_revenue_float >= 1000000,
            'progress': min(100.0, (total_revenue_float / 1000000) * 100) if total_revenue_float < 1000000 else 100.0,
            'remaining': max(0, 1000000 - total_revenue_float),
            'current_revenue': total_revenue_float
        },
    ]
    
    unlocked_count = sum(1 for award in revenue_awards if award['is_unlocked'])
    total_count = len(revenue_awards)
    
    # O RETURN CRÍTICO DO RANKING V2.0
    return render_template('ranking.html',
                           ranking=ranking_data,
                           my_position=my_position_number,
                           next_user=next_user,
                           period=period,
                           my_achievements=my_achievements,
                           all_achievements_data=achievements_data,
                           show_name_modal=show_name_modal,
                           current_ranking_display_name=current_user.ranking_display_name,
                           achievements_by_category=categories,
                           revenue_awards=revenue_awards,
                           total_revenue=total_revenue_float,
                           unlocked_awards_count=unlocked_count,
                           total_awards_count=total_count)


@dashboard_bp.route('/api/ranking/save-display-name', methods=['POST'])
@login_required
@csrf.exempt
def save_ranking_display_name():
    """Salva nome de exibição no ranking"""
    data = request.get_json()
    display_name = data.get('display_name', '').strip()
    
    if not display_name or len(display_name) < 3:
        return jsonify({'error': 'Nome deve ter pelo menos 3 caracteres'}), 400
    
    if len(display_name) > 50:
        return jsonify({'error': 'Nome deve ter no máximo 50 caracteres'}), 400
    
    try:
        current_user.ranking_display_name = display_name
        db.session.commit()
        logger.info(f"Ranking display name atualizado: {current_user.email} -> {display_name}")
        return jsonify({'success': True, 'display_name': display_name})
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao salvar display name: {e}")
        return jsonify({'error': 'Erro ao salvar nome de exibição'}), 500


# ============================================================================
# CHAT ROUTES
# ============================================================================

@dashboard_bp.route('/chat')
@login_required
def chat():
    """Página de chat com leads — otimizado para escala"""
    bots = Bot.query.filter(
        Bot.user_id == current_user.id,
        Bot.is_active == True,
        db.exists().where(
            db.and_(
                BotUser.bot_id == Bot.id,
                BotUser.archived == False
            )
        )
    ).order_by(Bot.id).limit(100).all()

    if not bots:
        return render_template('chat.html', bots=[])

    bot_ids = [b.id for b in bots]

    conv_rows = db.session.query(
        BotUser.bot_id,
        func.count(BotUser.id).label('total')
    ).filter(
        BotUser.bot_id.in_(bot_ids),
        BotUser.archived == False
    ).group_by(BotUser.bot_id).all()
    conv_map = {r.bot_id: r.total for r in conv_rows}

    unread_rows = db.session.query(
        BotMessage.bot_id,
        func.count(BotMessage.id).label('total')
    ).filter(
        BotMessage.bot_id.in_(bot_ids),
        BotMessage.direction == 'incoming',
        BotMessage.is_read == False
    ).group_by(BotMessage.bot_id).all()
    unread_map = {r.bot_id: r.total for r in unread_rows}

    bots_list = [{
        'id': b.id,
        'name': b.name,
        'username': getattr(b, 'username', ''),
        'is_running': getattr(b, 'is_running', False),
        'is_active': getattr(b, 'is_active', True),
        'total_conversations': conv_map.get(b.id, 0),
        'unread_count': unread_map.get(b.id, 0),
    } for b in bots]

    return render_template('chat.html', bots=bots_list)


@dashboard_bp.route('/api/chat/conversations/<int:bot_id>')
@login_required
def get_chat_conversations(bot_id):
    """Retorna lista de conversas para um bot específico"""
    from internal_logic.core.models import BotUser, BotMessage
    from sqlalchemy import func
    
    # Verificar se bot pertence ao usuário
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    
    # Parâmetros de filtro e paginação
    filter_type = request.args.get('filter', 'all')
    search_query = request.args.get('search', '').strip()
    offset = request.args.get('offset', 0, type=int)
    limit = request.args.get('limit', 50, type=int)
    limit = min(limit, 200)
    
    # Query base: BotUsers do bot
    query = BotUser.query.filter_by(bot_id=bot_id, archived=False)
    
    # Aplicar filtro de busca
    if search_query:
        query = query.filter(
            db.or_(
                BotUser.first_name.ilike(f'%{search_query}%'),
                BotUser.username.ilike(f'%{search_query}%'),
                BotUser.telegram_user_id.ilike(f'%{search_query}%')
            )
        )
    
    # Query auxiliar para IDs de pagamento (reutilizada nos filtros)
    def _get_payment_user_ids(bot_id, status_filter=None):
        """Retorna lista de customer_user_id sem prefixo user_ para um bot."""
        q = db.session.query(Payment.customer_user_id).filter(Payment.bot_id == bot_id)
        if status_filter:
            q = q.filter(Payment.status == status_filter)
        rows = q.distinct().all()
        result = []
        for row in rows:
            if row[0]:
                uid = str(row[0]).replace('user_', '') if str(row[0]).startswith('user_') else str(row[0])
                result.append(uid)
        return result
    
    # Aplicar filtro de tipo
    if filter_type == 'paid':
        paid_ids = _get_payment_user_ids(bot_id, status_filter='paid')
        if paid_ids:
            query = query.filter(BotUser.telegram_user_id.in_(paid_ids))
        else:
            query = query.filter(BotUser.id == -1)
    elif filter_type == 'pix_generated':
        pix_ids = _get_payment_user_ids(bot_id)
        if pix_ids:
            query = query.filter(BotUser.telegram_user_id.in_(pix_ids))
        else:
            query = query.filter(BotUser.id == -1)
    elif filter_type == 'only_entered':
        payment_ids = _get_payment_user_ids(bot_id)
        if payment_ids:
            query = query.filter(~BotUser.telegram_user_id.in_(payment_ids))
    
    # Contar total (para paginação)
    total_count = query.count()
    
    # Buscar conversas com paginação
    bot_users = query.order_by(BotUser.last_interaction.desc()).offset(offset).limit(limit).all()

    if not bot_users:
        return jsonify({'success': True, 'conversations': [], 'total': 0, 'total_count': 0})

    telegram_user_id_strs = [str(u.telegram_user_id) for u in bot_users]

    # Batch 1: última mensagem por usuário (via MAX(id) - determinístico)
    max_msg_subq = db.session.query(
        BotMessage.telegram_user_id,
        func.max(BotMessage.id).label('max_id')
    ).filter(
        BotMessage.bot_id == bot_id,
        BotMessage.telegram_user_id.in_(telegram_user_id_strs)
    ).group_by(BotMessage.telegram_user_id).subquery()

    last_messages = db.session.query(BotMessage).join(
        max_msg_subq,
        db.and_(
            BotMessage.id == max_msg_subq.c.max_id,
            BotMessage.bot_id == bot_id
        )
    ).all()
    last_msg_map = {str(m.telegram_user_id): m for m in last_messages}

    # Batch 2: contagem de não lidas por usuário
    unread_counts = dict(
        db.session.query(
            BotMessage.telegram_user_id,
            func.count(BotMessage.id)
        ).filter(
            BotMessage.bot_id == bot_id,
            BotMessage.telegram_user_id.in_(telegram_user_id_strs),
            BotMessage.direction == 'incoming',
            BotMessage.is_read == False
        ).group_by(BotMessage.telegram_user_id).all()
    )

    # Batch 3: dados de pagamento agregados por usuário
    all_customer_ids = telegram_user_id_strs + [f'user_{t}' for t in telegram_user_id_strs]
    payments = db.session.query(
        Payment.customer_user_id, Payment.status, Payment.amount
    ).filter(
        Payment.bot_id == bot_id,
        Payment.customer_user_id.in_(all_customer_ids)
    ).all()

    payment_data = {}
    for p in payments:
        if not p.customer_user_id:
            continue
        key = p.customer_user_id.replace('user_', '') if p.customer_user_id.startswith('user_') else p.customer_user_id
        if key not in payment_data:
            payment_data[key] = {'has_paid': False, 'has_pix': False, 'total_spent': 0.0}
        payment_data[key]['has_pix'] = True
        if p.status == 'paid':
            payment_data[key]['has_paid'] = True
            payment_data[key]['total_spent'] += float(p.amount or 0)

    # Enriquecer dados
    conversations = []
    for bot_user in bot_users:
        tid = str(bot_user.telegram_user_id)
        lm = last_msg_map.get(tid)
        ur = unread_counts.get(tid, 0)
        pd = payment_data.get(tid, {'has_paid': False, 'has_pix': False, 'total_spent': 0.0})

        conversations.append({
            'bot_user_id': bot_user.id,
            'telegram_user_id': bot_user.telegram_user_id,
            'first_name': bot_user.first_name or 'Sem nome',
            'username': bot_user.username,
            'last_interaction': bot_user.last_interaction.isoformat() if bot_user.last_interaction else None,
            'last_message': {
                'text': lm.message_text[:50] + '...' if lm and lm.message_text and len(lm.message_text) > 50 else (lm.message_text if lm else None),
                'created_at': lm.created_at.isoformat() if lm else None,
                'direction': lm.direction if lm else None
            } if lm else None,
            'unread_count': ur,
            'has_paid': pd['has_paid'],
            'has_pix': pd['has_pix'],
            'total_spent': pd['total_spent'],
            'status': 'paid' if pd['has_paid'] else 'pix_generated' if pd['has_pix'] else 'only_entered'
        })

    return jsonify({
        'success': True,
        'conversations': conversations,
        'total': len(conversations),
        'total_count': total_count,
        'has_more': (offset + limit) < total_count
    })


@dashboard_bp.route('/api/chat/messages/<int:bot_id>/<telegram_user_id>', methods=['GET'])
@login_required
def get_chat_messages(bot_id, telegram_user_id):
    """Retorna mensagens de uma conversa específica"""
    from internal_logic.core.models import BotUser, BotMessage
    from datetime import timezone, timedelta
    
    # Verificar se bot pertence ao usuário
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    
    # Buscar bot_user
    bot_user = BotUser.query.filter_by(
        bot_id=bot_id,
        telegram_user_id=telegram_user_id,
        archived=False
    ).first()
    
    if not bot_user:
        return jsonify({
            'success': False,
            'error': 'Conversa não encontrada',
            'messages': []
        }), 404
    
    # Buscar mensagens novas usando timestamp
    since_timestamp = request.args.get('since_timestamp', type=str)
    has_more = False
    
    BRAZIL_TZ_OFFSET = timedelta(hours=-3)
    
    if since_timestamp:
        try:
            since_timestamp_clean = since_timestamp.replace('Z', '+00:00')
            if '+' not in since_timestamp_clean and since_timestamp_clean.count(':') == 2:
                since_timestamp_clean += '+00:00'
            since_dt_utc = datetime.fromisoformat(since_timestamp_clean)
            
            if since_dt_utc.tzinfo is not None:
                since_dt_utc = since_dt_utc.astimezone(timezone.utc).replace(tzinfo=None)
            
            since_dt_brazil = since_dt_utc + BRAZIL_TZ_OFFSET
            since_dt_brazil_with_margin = since_dt_brazil - timedelta(seconds=20)
            
            messages = BotMessage.query.filter(
                BotMessage.bot_id == bot_id,
                BotMessage.telegram_user_id == telegram_user_id,
                BotMessage.created_at > since_dt_brazil_with_margin
            ).order_by(BotMessage.created_at.asc()).limit(50).all()
            
            if len(messages) == 0:
                recent_messages = BotMessage.query.filter_by(
                    bot_id=bot_id,
                    telegram_user_id=telegram_user_id
                ).order_by(BotMessage.created_at.desc()).limit(10).all()
                
                messages = [msg for msg in recent_messages if msg.created_at > since_dt_brazil_with_margin]
                messages.reverse()
        except Exception as e:
            logger.error(f"Erro ao parsear since_timestamp '{since_timestamp}': {e}")
            messages = BotMessage.query.filter_by(
                bot_id=bot_id,
                telegram_user_id=telegram_user_id
            ).order_by(BotMessage.created_at.desc()).limit(50).all()
            messages.reverse()
    else:
        offset = request.args.get('offset', 0, type=int)
        limit = request.args.get('limit', 50, type=int)
        limit = min(limit, 200)
        
        total_count = BotMessage.query.filter_by(
            bot_id=bot_id,
            telegram_user_id=telegram_user_id
        ).count()
        
        messages = BotMessage.query.filter_by(
            bot_id=bot_id,
            telegram_user_id=telegram_user_id
        ).order_by(BotMessage.created_at.desc()).offset(offset).limit(limit).all()
        
        messages.reverse()
        
        has_more = (offset + limit) < total_count
        
        # Marcar mensagens como lidas apenas na primeira carga
        try:
            BotMessage.query.filter_by(
                bot_id=bot_id,
                telegram_user_id=telegram_user_id,
                direction='incoming',
                is_read=False
            ).update({'is_read': True})
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            logger.warning(f"Erro ao marcar mensagens como lidas: {e}")
    
    messages_data = [msg.to_dict() for msg in messages]
    
    return jsonify({
        'success': True,
        'bot_user': bot_user.to_dict(),
        'messages': messages_data,
        'total': len(messages_data),
        'has_more': has_more,
        'offset': request.args.get('offset', 0, type=int) if not since_timestamp else 0,
        'limit': request.args.get('limit', 50, type=int) if not since_timestamp else 50
    })


@dashboard_bp.route('/api/chat/send-message/<int:bot_id>/<telegram_user_id>', methods=['POST'])
@login_required
@csrf.exempt
def send_chat_message(bot_id, telegram_user_id):
    """Envia mensagem para um lead via Telegram"""
    from internal_logic.core.models import BotUser, BotMessage
    import uuid
    
    # Verificar se bot pertence ao usuário
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    
    # Verificar se bot está rodando
    if not bot.is_running:
        return jsonify({'success': False, 'error': 'Bot não está online. Inicie o bot primeiro.'}), 400
    
    # Buscar bot_user
    bot_user = BotUser.query.filter_by(
        bot_id=bot_id,
        telegram_user_id=telegram_user_id,
        archived=False
    ).first_or_404()
    
    data = request.get_json()
    message_text = data.get('message', '').strip()
    
    if not message_text:
        return jsonify({'success': False, 'error': 'Mensagem não pode estar vazia'}), 400
    
    try:
        # BotManager cacheado por user_id (evita overhead de criação)
        local_bot_manager = _get_bot_manager(current_user.id)
        
        # Enviar mensagem via Telegram API
        result = local_bot_manager.send_telegram_message(
            token=bot.token,
            chat_id=telegram_user_id,
            message=message_text,
            media_url=None,
            buttons=None
        )
        
        if result:
            if isinstance(result, dict) and result.get('ok'):
                telegram_msg_id = result.get('result', {}).get('message_id')
                message_id = str(telegram_msg_id) if telegram_msg_id else str(uuid.uuid4().hex)
            elif result is True:
                message_id = str(uuid.uuid4().hex)
            else:
                return jsonify({'success': False, 'error': 'Falha ao enviar mensagem'}), 500
            
            # Salvar mensagem no banco
            bot_message = BotMessage(
                bot_id=bot_id,
                bot_user_id=bot_user.id,
                telegram_user_id=telegram_user_id,
                message_id=message_id,
                message_text=message_text,
                message_type='text',
                direction='outgoing',
                is_read=True
            )
            db.session.add(bot_message)
            
            # Atualizar last_interaction do bot_user
            bot_user.last_interaction = get_brazil_time()
            
            db.session.commit()
            
            logger.info(f"Mensagem enviada para {telegram_user_id} via bot {bot_id}")
            
            return jsonify({
                'success': True,
                'message_id': bot_message.id,
                'telegram_message_id': message_id
            })
        else:
            return jsonify({'success': False, 'error': 'Falha ao enviar mensagem'}), 500
            
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao enviar mensagem: {e}", exc_info=True)
        return jsonify({'success': False, 'error': 'Erro ao enviar mensagem'}), 500
    

@dashboard_bp.route('/api/chat/send-media/<int:bot_id>/<telegram_user_id>', methods=['POST'])
@login_required
@csrf.exempt
def send_chat_media(bot_id, telegram_user_id):
    """Envia foto/vídeo para um lead via Telegram"""
    from internal_logic.core.models import BotUser, BotMessage
    import uuid
    import tempfile
    
    # Verificar se bot pertence ao usuário
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    
    if not bot.is_running:
        return jsonify({'success': False, 'error': 'Bot não está online. Inicie o bot primeiro.'}), 400
    
    bot_user = BotUser.query.filter_by(
        bot_id=bot_id,
        telegram_user_id=telegram_user_id,
        archived=False
    ).first_or_404()
    
    if 'file' not in request.files:
        return jsonify({'success': False, 'error': 'Nenhum arquivo enviado'}), 400
    
    file = request.files['file']
    if file.filename == '':
        return jsonify({'success': False, 'error': 'Arquivo vazio'}), 400
    
    message_text = request.form.get('message', '').strip()
    
    filename = file.filename.lower()
    if filename.endswith(('.jpg', '.jpeg', '.png', '.gif', '.webp')):
        media_type = 'photo'
    elif filename.endswith(('.mp4', '.avi', '.mov', '.mkv', '.webm')):
        media_type = 'video'
    else:
        media_type = 'document'
    
    file.seek(0, os.SEEK_END)
    file_size = file.tell()
    file.seek(0)
    
    max_size = 50 * 1024 * 1024 if media_type == 'video' else 10 * 1024 * 1024
    if file_size > max_size:
        return jsonify({
            'success': False, 
            'error': f'Arquivo muito grande. Máximo: {max_size // (1024*1024)}MB'
        }), 400
    
    temp_file_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=os.path.splitext(file.filename)[1]) as temp_file:
            file.save(temp_file.name)
            temp_file_path = temp_file.name
        
        local_bot_manager = _get_bot_manager(current_user.id)
        
        result = local_bot_manager.send_telegram_file(
            token=bot.token,
            chat_id=telegram_user_id,
            file_path=temp_file_path,
            message=message_text,
            media_type=media_type,
            buttons=None
        )
        
        if result and isinstance(result, dict) and result.get('ok'):
            telegram_msg_id = result.get('result', {}).get('message_id')
            message_id = str(telegram_msg_id) if telegram_msg_id else str(uuid.uuid4().hex)
            
            bot_user.last_interaction = get_brazil_time()
            db.session.commit()
            
            return jsonify({
                'success': True,
                'message_id': message_id,
                'media_type': media_type,
                'telegram_message_id': message_id
            })
        else:
            error_msg = result.get('description', 'Falha ao enviar arquivo') if isinstance(result, dict) else 'Falha ao enviar arquivo'
            return jsonify({'success': False, 'error': error_msg}), 500
            
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao enviar arquivo: {e}", exc_info=True)
        return jsonify({'success': False, 'error': 'Erro ao enviar arquivo'}), 500
    finally:
        if temp_file_path and os.path.exists(temp_file_path):
            try:
                os.unlink(temp_file_path)
            except Exception as e:
                logger.warning(f"Erro ao remover arquivo temporário: {e}")


@dashboard_bp.route('/api/chat/customer-profile/<int:bot_id>/<telegram_user_id>')
@login_required
def get_customer_profile(bot_id, telegram_user_id):
    try:
        bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()

        bot_user = BotUser.query.filter_by(
            bot_id=bot_id,
            telegram_user_id=telegram_user_id
        ).first()

        if not bot_user:
            return jsonify({'success': False, 'error': 'Usuário não encontrado'}), 404

        tracking = {
            'campaign_code': bot_user.campaign_code,
            'fbclid': bot_user.fbclid,
            'fbp': bot_user.fbp,
            'fbc': bot_user.fbc,
            'utm_source': bot_user.utm_source,
            'utm_medium': bot_user.utm_medium,
            'utm_campaign': bot_user.utm_campaign,
            'utm_content': bot_user.utm_content,
            'utm_term': bot_user.utm_term,
            'tracking_session_id': bot_user.tracking_session_id,
            'click_timestamp': bot_user.click_timestamp.isoformat() if bot_user.click_timestamp else None,
            'click_context_url': bot_user.last_click_context_url,
            'external_id': bot_user.external_id,
        }

        device = {
            'ip_address': bot_user.ip_address,
            'user_agent': bot_user.user_agent,
            'device_type': bot_user.device_type,
            'os_type': bot_user.os_type,
            'browser': bot_user.browser,
            'device_model': bot_user.device_model,
        }

        demographic = {
            'customer_age': bot_user.customer_age,
            'customer_city': bot_user.customer_city,
            'customer_state': bot_user.customer_state,
            'customer_country': bot_user.customer_country,
            'customer_gender': bot_user.customer_gender,
        }

        activity = {
            'first_interaction': bot_user.first_interaction.isoformat() if bot_user.first_interaction else None,
            'last_interaction': bot_user.last_interaction.isoformat() if bot_user.last_interaction else None,
            'welcome_sent': bot_user.welcome_sent,
            'meta_pageview_sent': bot_user.meta_pageview_sent,
        }

        payments_query = Payment.query.filter_by(
            bot_id=bot_id,
            customer_user_id=str(telegram_user_id)
        ).order_by(Payment.created_at.desc()).limit(10).all()

        payments = [{
            'id': p.id,
            'amount': p.amount,
            'net_amount': p.net_amount,
            'status': p.status,
            'gateway_type': p.gateway_type,
            'product_name': p.product_name,
            'created_at': p.created_at.isoformat() if p.created_at else None,
            'paid_at': p.paid_at.isoformat() if p.paid_at else None,
            'meta_purchase_sent': p.meta_purchase_sent,
            'meta_pixel_id': p.meta_pixel_id,
            'pool_id': p.pool_id,
            'delivery_token': p.delivery_token,
        } for p in payments_query]

        pool_info = None
        if payments_query:
            last_with_pool = next((p for p in payments_query if p.pool_id), None)
            if last_with_pool and last_with_pool.pool:
                pool_info = {
                    'id': last_with_pool.pool.id,
                    'name': last_with_pool.pool.name,
                    'meta_pixel_id': last_with_pool.pool.meta_pixel_id,
                }
            # Fallback: buscar pool pelo meta_pixel_id se nenhum payment tem pool_id FK
            if not pool_info:
                first_with_pixel = next((p for p in payments_query if p.meta_pixel_id), None)
                if first_with_pixel and first_with_pixel.meta_pixel_id:
                    pool_by_pixel = RedirectPool.query.filter_by(
                        meta_pixel_id=first_with_pixel.meta_pixel_id
                    ).first()
                    if pool_by_pixel:
                        pool_info = {
                            'id': pool_by_pixel.id,
                            'name': pool_by_pixel.name,
                            'meta_pixel_id': pool_by_pixel.meta_pixel_id,
                        }

        return jsonify({
            'success': True,
            'customer': {
                'basic': {
                    'first_name': bot_user.first_name,
                    'username': bot_user.username,
                    'telegram_user_id': bot_user.telegram_user_id,
                },
                'tracking': tracking,
                'device': device,
                'demographic': demographic,
                'activity': activity,
                'payments': payments,
                'pool': pool_info,
            }
        })
    except Exception as e:
        logger.error(f"Erro ao carregar perfil do cliente: {e}", exc_info=True)
        return jsonify({'success': False, 'error': str(e)}), 500


@dashboard_bp.route('/api/chat/media/<int:bot_id>/<file_id>')
@login_required
def get_chat_media(bot_id, file_id):
    """Proxy para exibir mídia do Telegram com cache local"""
    import requests
    from flask import Response
    import hashlib
    
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    
    if not bot.token:
        return jsonify({'error': 'Token não encontrado'}), 400
    
    # Cache local: mesmo file_id retorna sempre o mesmo arquivo
    cache_key = hashlib.md5(f"{bot_id}:{file_id}".encode()).hexdigest()
    cache_dir = os.path.join(current_app.instance_path, 'media_cache')
    cache_path = os.path.join(cache_dir, cache_key)
    
    # Verificar cache local (válido por 1 hora)
    if os.path.exists(cache_path):
        mtime = os.path.getmtime(cache_path)
        if time.time() - mtime < 3600:
            content_type = 'application/octet-stream'
            if os.path.exists(cache_path + '.mime'):
                with open(cache_path + '.mime', 'r') as f:
                    content_type = f.read()
            with open(cache_path, 'rb') as f:
                cached_data = f.read()
            return Response(
                cached_data,
                mimetype=content_type,
                headers={'Cache-Control': 'public, max-age=3600'}
            )
    
    try:
        get_file_url = f"https://api.telegram.org/bot{bot.token}/getFile"
        response = requests.get(get_file_url, params={'file_id': file_id}, timeout=10)
        
        if response.status_code != 200:
            return jsonify({'error': 'Erro ao obter arquivo'}), 500
        
        data = response.json()
        if not data.get('ok'):
            return jsonify({'error': 'Arquivo não encontrado'}), 404
        
        file_path = data.get('result', {}).get('file_path')
        if not file_path:
            return jsonify({'error': 'File path não encontrado'}), 404
        
        file_url = f"https://api.telegram.org/file/bot{bot.token}/{file_path}"
        file_response = requests.get(file_url, timeout=30, stream=True)
        
        if file_response.status_code != 200:
            return jsonify({'error': 'Erro ao baixar arquivo'}), 500
        
        # Salvar no cache local
        try:
            os.makedirs(cache_dir, exist_ok=True)
            with open(cache_path, 'wb') as f:
                for chunk in file_response.iter_content(chunk_size=8192):
                    f.write(chunk)
            content_type = file_response.headers.get('Content-Type', 'application/octet-stream')
            with open(cache_path + '.mime', 'w') as f:
                f.write(content_type)
        except Exception as e:
            logger.warning(f"Erro ao salvar cache de mídia: {e}")
        
        # Servir arquivo do cache
        if os.path.exists(cache_path):
            with open(cache_path, 'rb') as f:
                cached_data = f.read()
            return Response(
                cached_data,
                mimetype=file_response.headers.get('Content-Type', 'application/octet-stream'),
                headers={
                    'Cache-Control': 'public, max-age=3600'
                }
            )
        return Response(
            file_response.iter_content(chunk_size=8192),
            mimetype=file_response.headers.get('Content-Type', 'application/octet-stream'),
            headers={
                'Cache-Control': 'public, max-age=3600'
            }
        )
        
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao obter mídia: {e}", exc_info=True)
        return jsonify({'error': 'Erro ao obter mídia'}), 500


# ============================================================================
# SETTINGS ROUTES
# ============================================================================

@dashboard_bp.route('/settings')
@login_required
def settings():
    """Página de configurações"""
    return render_template('settings.html')


@dashboard_bp.route('/api/user/profile', methods=['PUT'])
@login_required
@csrf.exempt
def update_profile():
    """Atualiza perfil do usuário"""
    data = request.json
    
    try:
        if 'full_name' in data:
            current_user.full_name = data['full_name']
        
        if 'email' in data and data['email'] != current_user.email:
            if User.query.filter_by(email=data['email']).first():
                return jsonify({'error': 'Email já cadastrado'}), 400
            current_user.email = data['email']
        
        db.session.commit()
        logger.info(f"Perfil atualizado: {current_user.email}")
        return jsonify(current_user.to_dict())
    
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao atualizar perfil: {e}")
        return jsonify({'error': 'Erro ao atualizar perfil'}), 500


@dashboard_bp.route('/api/user/password', methods=['PUT'])
@login_required
@csrf.exempt
def update_password():
    """Atualiza senha do usuário"""
    data = request.json
    
    if not current_user.check_password(data.get('current_password')):
        return jsonify({'error': 'Senha atual incorreta'}), 400
    
    try:
        current_user.set_password(data.get('new_password'))
        db.session.commit()
        logger.info(f"Senha atualizada: {current_user.email}")
        return jsonify({'message': 'Senha atualizada com sucesso'})
    
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao atualizar senha: {e}")
        return jsonify({'error': 'Erro ao atualizar senha'}), 500


# ============================================================================
# REDIRECT POOLS ROUTES
# ============================================================================

@dashboard_bp.route('/redirect-pools')
@login_required
def redirect_pools_page():
    """Página de gerenciamento de pools de redirecionamento"""
    bots = Bot.query.filter_by(user_id=current_user.id, is_active=True).limit(200).all()
    return render_template('redirect_pools.html', bots=bots)


@dashboard_bp.route('/api/redirect-pools')
@login_required
def get_redirect_pools():
    """Retorna lista de pools do usuário"""
    from internal_logic.core.models import RedirectPool
    
    # 🔍 LOG SENIOR: Rastrear falha na listagem
    logger.info(f"🔍 [GET_POOLS] User ID: {current_user.id} | Email: {current_user.email}")
    
    try:
        # Busca direta por user_id
        pools = RedirectPool.query.filter_by(user_id=current_user.id).limit(100).all()
        
        logger.info(f"✅ [GET_POOLS] Encontrados {len(pools)} pools para o usuário {current_user.id}")
        
        # Log detalhado dos pools encontrados (apenas IDs e nomes para segurança)
        for p in pools:
            logger.debug(f"   - Pool ID: {p.id} | Name: {p.name}")
        
        # Incluir analytics de hoje na listagem
        pool_list = []
        for p in pools:
            pd = p.to_dict()
            try:
                row = db.session.execute(
                    text("SELECT total_hits, cloaker_blocked, passed_cloaker, bot_selected, redirect_rendered, arrived_at_telegram "
                         "FROM redirect_pool_analytics WHERE pool_id = :pid AND date = CURRENT_DATE"),
                    {'pid': p.id}
                ).fetchone()
                if row:
                    pd['analytics_today'] = {
                        'total_hits': row[0],
                        'cloaker_blocked': row[1],
                        'passed_cloaker': row[2],
                        'bot_selected': row[3],
                        'redirect_rendered': row[4],
                        'arrived_at_telegram': row[5],
                    }
                else:
                    pd['analytics_today'] = {'total_hits': 0, 'cloaker_blocked': 0, 'passed_cloaker': 0, 'bot_selected': 0, 'redirect_rendered': 0, 'arrived_at_telegram': 0}
            except Exception:
                pd['analytics_today'] = {'total_hits': 0, 'cloaker_blocked': 0, 'passed_cloaker': 0, 'bot_selected': 0, 'redirect_rendered': 0, 'arrived_at_telegram': 0}
            pool_list.append(pd)
            
        return jsonify(pool_list)
        
    except Exception as e:
        logger.error(f"❌ [GET_POOLS] Erro ao listar pools: {e}", exc_info=True)
        return jsonify({'error': 'Erro interno ao carregar redirecionadores'}), 500


@dashboard_bp.route('/api/redirect-pools/<int:pool_id>', methods=['GET'])
@login_required
def get_redirect_pool_detail(pool_id):
    """
    Obtém detalhes de um pool específico com seus relacionamentos
    (Migrado do laboratório - rota faltante)
    """
    from internal_logic.core.models import RedirectPool, PoolBot
    
    pool = RedirectPool.query.filter_by(id=pool_id, user_id=current_user.id).first_or_404()
    
    # Incluir lista de bots (serializados)
    pool_data = pool.to_dict()
    pool_data['bots'] = [pb.to_dict() for pb in pool.pool_bots]
    
    # Analytics do funil (ultimos 7 dias)
    try:
        today = func.current_date()
        week_ago = func.current_date() - text("INTERVAL '7 days'")
        
        # Funnel de hoje
        today_row = db.session.execute(
            text("SELECT total_hits, cloaker_blocked, passed_cloaker, bot_selected, redirect_rendered, arrived_at_telegram "
                 "FROM redirect_pool_analytics WHERE pool_id = :pid AND date = CURRENT_DATE"),
            {'pid': pool_id}
        ).fetchone()
        
        if today_row:
            pool_data['analytics_today'] = {
                'total_hits': today_row[0],
                'cloaker_blocked': today_row[1],
                'passed_cloaker': today_row[2],
                'bot_selected': today_row[3],
                'redirect_rendered': today_row[4],
                'arrived_at_telegram': today_row[5],
            }
        else:
            pool_data['analytics_today'] = {'total_hits': 0, 'cloaker_blocked': 0, 'passed_cloaker': 0, 'bot_selected': 0, 'redirect_rendered': 0, 'arrived_at_telegram': 0}
        
        # Ultimos 7 dias
        rows = db.session.execute(
            text("SELECT date, total_hits, cloaker_blocked, passed_cloaker, bot_selected, redirect_rendered, arrived_at_telegram "
                 "FROM redirect_pool_analytics WHERE pool_id = :pid AND date >= :week "
                 "ORDER BY date DESC LIMIT 7"),
            {'pid': pool_id, 'week': week_ago}
        ).fetchall()
        
        pool_data['analytics_weekly'] = [
            {
                'date': str(r[0]),
                'total_hits': r[1],
                'cloaker_blocked': r[2],
                'passed_cloaker': r[3],
                'bot_selected': r[4],
                'redirect_rendered': r[5],
                'arrived_at_telegram': r[6],
            }
            for r in rows
        ]
        
        # Totais agregados
        totals = db.session.execute(
            text("SELECT COALESCE(SUM(total_hits), 0), COALESCE(SUM(cloaker_blocked), 0), "
                 "COALESCE(SUM(passed_cloaker), 0), COALESCE(SUM(bot_selected), 0), "
                 "COALESCE(SUM(redirect_rendered), 0), COALESCE(SUM(arrived_at_telegram), 0) "
                 "FROM redirect_pool_analytics WHERE pool_id = :pid"),
            {'pid': pool_id}
        ).fetchone()
        
        pool_data['analytics_totals'] = {
            'total_hits': totals[0],
            'cloaker_blocked': totals[1],
            'passed_cloaker': totals[2],
            'bot_selected': totals[3],
            'redirect_rendered': totals[4],
            'arrived_at_telegram': totals[5],
        }
    except Exception as e:
        logger.warning(f"Erro ao carregar analytics do pool {pool_id}: {e}")
        pool_data['analytics_today'] = {'total_hits': 0, 'cloaker_blocked': 0, 'passed_cloaker': 0, 'bot_selected': 0, 'redirect_rendered': 0, 'arrived_at_telegram': 0}
        pool_data['analytics_weekly'] = []
        pool_data['analytics_totals'] = None
    
    return jsonify(pool_data)


@dashboard_bp.route('/api/redirect-pools/<int:pool_id>/bots/<int:pool_bot_id>', methods=['PUT'])
@login_required
@csrf.exempt
def update_pool_bot_config(pool_id, pool_bot_id):
    """
    Atualiza configurações do bot no pool (weight, priority, enabled)
    (Migrado do laboratório - rota faltante)
    """
    from internal_logic.core.models import RedirectPool, PoolBot
    
    pool = RedirectPool.query.filter_by(id=pool_id, user_id=current_user.id).first_or_404()
    pool_bot = PoolBot.query.filter_by(id=pool_bot_id, pool_id=pool_id).first_or_404()
    
    data = request.get_json()
    
    if 'weight' in data:
        pool_bot.weight = max(1, int(data['weight']))
    
    if 'priority' in data:
        pool_bot.priority = int(data['priority'])
    
    if 'is_active' in data:
        pool_bot.is_enabled = data['is_active']
    
    db.session.commit()
    
    logger.info(f"Configurações do bot {pool_bot.bot_id} no pool {pool_id} atualizadas")
    
    return jsonify({
        'message': 'Configurações atualizadas!',
        'pool_bot': pool_bot.to_dict()
    })


@dashboard_bp.route('/api/redirect-pools', methods=['POST'])
@login_required
@csrf.exempt
def create_redirect_pool():
    """Cria novo pool de redirecionamento"""
    from internal_logic.core.models import RedirectPool
    import re
    
    data = request.get_json()
    name = data.get('name', '').strip()
    
    if not name:
        return jsonify({'error': 'Nome do pool é obrigatório'}), 400
    
    # Gerar slug a partir do nome
    slug = re.sub(r'[^a-zA-Z0-9-]', '-', name.lower())
    slug = re.sub(r'-+', '-', slug).strip('-')
    
    # Verificar se slug já existe
    existing = RedirectPool.query.filter_by(user_id=current_user.id, slug=slug).first()
    if existing:
        slug = f"{slug}-{current_user.id}"
    
    try:
        pool = RedirectPool(
            user_id=current_user.id,
            name=name,
            slug=slug,
            is_active=True,
            distribution_strategy=data.get('rotation_mode', 'round_robin')
        )
        db.session.add(pool)
        db.session.commit()
        
        logger.info(f"Pool criado: {name} ({slug}) por {current_user.email}")
        return jsonify({
            'success': True,
            'pool': {
                'id': pool.id,
                'name': pool.name,
                'slug': pool.slug
            }
        })
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao criar pool: {e}")
        return jsonify({'error': 'Erro ao criar pool'}), 500


@dashboard_bp.route('/api/redirect-pools/<int:pool_id>', methods=['PUT'])
@login_required
@csrf.exempt
def update_redirect_pool(pool_id):
    """Atualiza pool de redirecionamento"""
    from internal_logic.core.models import RedirectPool
    
    pool = RedirectPool.query.filter_by(id=pool_id, user_id=current_user.id).first_or_404()
    
    data = request.get_json()
    
    try:
        if 'name' in data:
            pool.name = data['name'].strip()
        if 'is_active' in data:
            pool.is_active = data['is_active']
        if 'rotation_mode' in data:
            pool.distribution_strategy = data['rotation_mode']
        if 'meta_pixel_id' in data:
            pool.meta_pixel_id = data['meta_pixel_id']
        if 'meta_tracking_enabled' in data:
            pool.meta_tracking_enabled = data['meta_tracking_enabled']
        
        db.session.commit()
        logger.info(f"Pool atualizado: {pool.name} por {current_user.email}")
        return jsonify({'success': True, 'pool': {'id': pool.id, 'name': pool.name}})
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao atualizar pool: {e}")
        return jsonify({'error': 'Erro ao atualizar pool'}), 500


@dashboard_bp.route('/api/redirect-pools/<int:pool_id>', methods=['DELETE'])
@login_required
@csrf.exempt
def delete_redirect_pool(pool_id):
    """Remove pool de redirecionamento"""
    from internal_logic.core.models import RedirectPool, PoolBot
    
    pool = RedirectPool.query.filter_by(id=pool_id, user_id=current_user.id).first_or_404()
    
    try:
        # Remover associações primeiro
        PoolBot.query.filter_by(pool_id=pool_id).delete()
        
        db.session.delete(pool)
        db.session.commit()
        
        logger.info(f"Pool removido: {pool.name} por {current_user.email}")
        return jsonify({'success': True})
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao remover pool: {e}")
        return jsonify({'error': 'Erro ao remover pool'}), 500


@dashboard_bp.route('/api/redirect-pools/<int:pool_id>/bots', methods=['POST'])
@login_required
@csrf.exempt
def add_bot_to_pool(pool_id):
    """Adiciona bot ao pool"""
    from internal_logic.core.models import RedirectPool, PoolBot
    
    pool = RedirectPool.query.filter_by(id=pool_id, user_id=current_user.id).first_or_404()
    
    data = request.get_json()
    bot_id = data.get('bot_id')
    
    if not bot_id:
        return jsonify({'error': 'bot_id é obrigatório'}), 400
    
    # Verificar se bot pertence ao usuário
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first()
    if not bot:
        return jsonify({'error': 'Bot não encontrado'}), 404
    
    # Verificar se bot já está no pool
    existing = PoolBot.query.filter_by(pool_id=pool_id, bot_id=bot_id).first()
    if existing:
        return jsonify({'error': 'Bot já está no pool'}), 400
    
    try:
        pool_bot = PoolBot(
            pool_id=pool_id,
            bot_id=bot_id,
            priority=data.get('priority', 1),
            is_enabled=True
        )
        db.session.add(pool_bot)
        db.session.commit()
        
        logger.info(f"Bot {bot_id} adicionado ao pool {pool_id}")
        return jsonify({'success': True})
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao adicionar bot ao pool: {e}")
        return jsonify({'error': 'Erro ao adicionar bot ao pool'}), 500


@dashboard_bp.route('/api/redirect-pools/<int:pool_id>/bots/<int:pool_bot_id>', methods=['DELETE'])
@login_required
@csrf.exempt
def remove_bot_from_pool(pool_id, pool_bot_id):
    """Remove bot do pool usando o ID da associação PoolBot"""
    from internal_logic.core.models import RedirectPool, PoolBot
    
    pool = RedirectPool.query.filter_by(id=pool_id, user_id=current_user.id).first_or_404()
    
    pool_bot = PoolBot.query.filter_by(pool_id=pool_id, id=pool_bot_id).first()
    if not pool_bot:
        return jsonify({'error': 'Bot não está no pool'}), 404
    
    try:
        db.session.delete(pool_bot)
        db.session.commit()
        
        logger.info(f"PoolBot {pool_bot_id} removido do pool {pool_id}")
        return jsonify({'success': True})
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao remover bot do pool: {e}")
        return jsonify({'error': 'Erro ao remover bot do pool'}), 500


@dashboard_bp.route('/api/redirect-pools/<int:pool_id>/rotate')
@login_required
def rotate_pool_bot(pool_id):
    """Retorna próximo bot na rotação do pool"""
    from internal_logic.core.models import RedirectPool, PoolBot
    
    pool = RedirectPool.query.filter_by(id=pool_id, user_id=current_user.id).first_or_404()
    
    # Buscar bots ativos no pool
    pool_bots = PoolBot.query.filter_by(
        pool_id=pool_id,
        is_enabled=True
    ).join(Bot).filter(
        Bot.is_active == True,
        Bot.token.isnot(None)
    ).order_by(PoolBot.priority.asc()).all()
    
    if not pool_bots:
        return jsonify({'error': 'Nenhum bot ativo no pool'}), 404
    
    # Rotacionar baseado no modo
    if pool.distribution_strategy == 'round_robin':
        # Implementação simples: usar timestamp para determinar índice
        import time
        idx = int(time.time()) % len(pool_bots)
        selected = pool_bots[idx]
    else:
        # Aleatório
        import random
        selected = random.choice(pool_bots)
    
    return jsonify({
        'success': True,
        'bot_id': selected.bot_id,
        'bot_username': selected.bot.username if selected.bot else None,
        'priority': selected.priority
    })


# ============================================================================
# META PIXEL POOL ROUTES (Migrado do laboratório)
# ============================================================================

@dashboard_bp.route('/api/redirect-pools/<int:pool_id>/meta-pixel', methods=['GET'])
@login_required
def get_pool_meta_pixel_config(pool_id):
    """
    Obtém configuração do Meta Pixel do pool
    (Migrado do laboratório - rota faltante)
    """
    from internal_logic.core.models import RedirectPool
    
    pool = RedirectPool.query.filter_by(id=pool_id, user_id=current_user.id).first_or_404()
    
    return jsonify({
        'pool_id': pool.id,
        'pool_name': pool.name,
        'meta_pixel_id': pool.meta_pixel_id if pool.meta_pixel_id else None,
        'meta_access_token': pool.meta_access_token,  # Criptografado no banco
        'meta_tracking_enabled': pool.meta_tracking_enabled,
        'meta_test_event_code': pool.meta_test_event_code if pool.meta_test_event_code else None,
        'meta_events_pageview': pool.meta_events_pageview,
        'meta_events_viewcontent': pool.meta_events_viewcontent,
        'meta_events_purchase': pool.meta_events_purchase,
        'meta_cloaker_enabled': pool.meta_cloaker_enabled,
        'meta_cloaker_param_name': 'grim',
        'meta_cloaker_param_value': pool.meta_cloaker_param_value if pool.meta_cloaker_param_value else None,
        'utmify_pixel_id': pool.utmify_pixel_id if pool.utmify_pixel_id else None
    })


@dashboard_bp.route('/api/redirect-pools/<int:pool_id>/meta-pixel', methods=['PUT'])
@login_required
@csrf.exempt
def update_pool_meta_pixel_config(pool_id):
    """
    Atualiza configuração do Meta Pixel do pool
    (Migrado do laboratório - rota faltante)
    """
    from internal_logic.core.models import RedirectPool
    
    pool = RedirectPool.query.filter_by(id=pool_id, user_id=current_user.id).first_or_404()
    
    data = request.get_json()
    
    # Atualizar campos do Meta Pixel
    if 'meta_pixel_id' in data:
        pool.meta_pixel_id = data['meta_pixel_id'].strip() if data['meta_pixel_id'] else None
    
    if 'meta_access_token' in data:
        token = data['meta_access_token'].strip()
        # Marcador de campo mascarado = token inalterado → manter o existente
        if token.startswith('...'):
            pass
        # Campo vazio = intenção de apagar → remover de fato
        elif not token:
            pool.meta_access_token = None
        # Preenchido = novo token
        else:
            pool.meta_access_token = token
    
    if 'meta_tracking_enabled' in data:
        pool.meta_tracking_enabled = bool(data['meta_tracking_enabled'])
    
    if 'meta_test_event_code' in data:
        pool.meta_test_event_code = data['meta_test_event_code'].strip() if data['meta_test_event_code'] else None
    
    if 'meta_events_pageview' in data:
        pool.meta_events_pageview = bool(data['meta_events_pageview'])
    
    if 'meta_events_viewcontent' in data:
        pool.meta_events_viewcontent = bool(data['meta_events_viewcontent'])
    
    if 'meta_events_purchase' in data:
        pool.meta_events_purchase = bool(data['meta_events_purchase'])
    
    if 'meta_cloaker_enabled' in data:
        pool.meta_cloaker_enabled = bool(data['meta_cloaker_enabled'])
    
    if 'meta_cloaker_param_value' in data:
        pool.meta_cloaker_param_value = data['meta_cloaker_param_value'].strip() if data['meta_cloaker_param_value'] else None
    
    if 'utmify_pixel_id' in data:
        pool.utmify_pixel_id = data['utmify_pixel_id'].strip() if data['utmify_pixel_id'] else None
    
    try:
        db.session.commit()
        logger.info(f"Configuração Meta Pixel atualizada para pool {pool_id}")
        return jsonify({
            'success': True,
            'pool_id': pool.id,
            'meta_tracking_enabled': pool.meta_tracking_enabled
        })
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao atualizar Meta Pixel do pool: {e}")
        return jsonify({'error': 'Erro ao atualizar Meta Pixel'}), 500


@dashboard_bp.route('/api/redirect-pools/<int:pool_id>/meta-pixel/test', methods=['POST'])
@login_required
@csrf.exempt
def test_pool_meta_pixel_connection(pool_id):
    """
    Testa conexão com Meta Pixel API
    (Migrado do laboratório - rota faltante)
    """
    pool = RedirectPool.query.filter_by(id=pool_id, user_id=current_user.id).first_or_404()
    
    data = request.get_json()
    pixel_id = data.get('pixel_id', '').strip()
    access_token = data.get('access_token', '').strip()
    
    if not pixel_id or not access_token:
        return jsonify({'error': 'Pixel ID e Access Token são obrigatórios'}), 400
    
    # Resposta simulada (em produção, implementar teste real com Meta API)
    return jsonify({
        'success': True,
        'message': 'Conexão testada (modo simulado)',
        'pixel_id': pixel_id
    })


# ============================================================================
# UTMIFY ROUTES (Migrado do laboratório)
# ============================================================================

@dashboard_bp.route('/api/redirect-pools/<int:pool_id>/generate-utmify-utms', methods=['POST'])
@login_required
@csrf.exempt
def generate_utmify_utms(pool_id):
    """
    Gera códigos de UTMs Utmify para Meta Ads
    (Migrado do laboratório - rota faltante)
    """
    from internal_logic.core.models import RedirectPool
    
    pool = RedirectPool.query.filter_by(id=pool_id, user_id=current_user.id).first_or_404()
    
    data = request.get_json()
    model = data.get('model', 'standard')
    base_url = data.get('base_url', f"{request.scheme}://{request.host}/go/{pool.slug}")
    
    # GARANTIR: base_url não deve conter parâmetros
    if '?' in base_url:
        base_url = base_url.split('?')[0]
    
    # Obter valor do grim se cloaker estiver ativo
    grim_value = None
    if pool.meta_cloaker_enabled and pool.meta_cloaker_param_value:
        grim_value = pool.meta_cloaker_param_value
    
    # Base dos UTMs (formato Utmify)
    base_utms = (
        "utm_source=FB"
        "&utm_campaign={{campaign.name}}|{{campaign.id}}"
        "&utm_medium={{adset.name}}|{{adset.id}}"
        "&utm_content={{ad.name}}|{{ad.id}}"
        "&utm_term={{placement}}"
    )
    
    utm_params = base_utms
    
    # Modelos específicos
    if model == "hotmart":
        xcod = data.get('xcod', '').strip()
        if not xcod:
            return jsonify({'error': 'xcod é obrigatório para modelo Hotmart'}), 400
        xcod_param = f"&xcod={xcod}{{campaign.name}}|{{campaign.id}}{xcod}{{adset.name}}|{{adset.id}}{xcod}{{ad.name}}|{{ad.id}}{xcod}{{placement}}"
        utm_params = f"{base_utms}{xcod_param}"
    elif model == "cartpanda":
        cid = data.get('cid', '').strip()
        if not cid:
            return jsonify({'error': 'cid é obrigatório para modelo Cartpanda'}), 400
        utm_params = f"{base_utms}&cid={cid}"
    elif model == "custom":
        utm_source = data.get('utm_source', 'FB').strip()
        utm_campaign = data.get('utm_campaign', '').strip()
        utm_medium = data.get('utm_medium', '').strip()
        utm_content = data.get('utm_content', '').strip()
        utm_term = data.get('utm_term', '').strip()
        utm_id = data.get('utm_id', '').strip()
        
        utm_parts = [f"utm_source={utm_source}"]
        if utm_campaign:
            utm_parts.append(f"utm_campaign={utm_campaign}")
        if utm_medium:
            utm_parts.append(f"utm_medium={utm_medium}")
        if utm_content:
            utm_parts.append(f"utm_content={utm_content}")
        if utm_term:
            utm_parts.append(f"utm_term={utm_term}")
        if utm_id:
            utm_parts.append(f"utm_id={utm_id}")
        
        utm_params = "&".join(utm_parts)
    
    # Adicionar grim se cloaker estiver ativo
    if grim_value:
        utm_params = f"{utm_params}&grim={grim_value}"
    
    return jsonify({
        'success': True,
        'model': model,
        'base_url': base_url,
        'website_url': base_url,
        'url_params': utm_params,
        'utm_params': utm_params,
        'grim': grim_value
    })


# ============================================================================
# META PIXEL ROUTES (DEPRECATED - Preferir configuração por pool)
# ============================================================================

@dashboard_bp.route('/bots/<int:bot_id>/meta-pixel')
@login_required
def meta_pixel_config_page(bot_id):
    """Página de configuração do Meta Pixel"""
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    return render_template('meta_pixel_config.html', bot=bot)


@dashboard_bp.route('/api/bots/<int:bot_id>/meta-pixel', methods=['GET'])
@login_required
def get_meta_pixel_config(bot_id):
    """[DEPRECATED] Retorna configuração atual do Meta Pixel do bot"""
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    
    return jsonify({
        'meta_pixel_id': bot.meta_pixel_id,
        'meta_tracking_enabled': bot.meta_tracking_enabled,
        'meta_test_event_code': bot.meta_test_event_code,
        'meta_events_pageview': bot.meta_events_pageview,
        'meta_events_viewcontent': bot.meta_events_viewcontent,
        'meta_events_purchase': bot.meta_events_purchase,
        'meta_cloaker_enabled': bot.meta_cloaker_enabled,
        'meta_cloaker_param_name': 'grim',
        'meta_cloaker_param_value': bot.meta_cloaker_param_value,
        'has_access_token': bool(bot.meta_access_token)
    })


@dashboard_bp.route('/api/bots/<int:bot_id>/meta-pixel', methods=['PUT'])
@login_required
@csrf.exempt
def update_meta_pixel_config(bot_id):
    """Atualiza configuração do Meta Pixel do bot"""
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    
    data = request.get_json()
    
    # Validar dados obrigatórios se tracking estiver ativo
    if data.get('meta_tracking_enabled'):
        pixel_id = data.get('meta_pixel_id', '').strip()
        access_token = data.get('meta_access_token', '').strip()
        
        if not pixel_id:
            return jsonify({'error': 'Pixel ID é obrigatório quando tracking está ativo'}), 400
        
        if not access_token:
            return jsonify({'error': 'Access Token é obrigatório quando tracking está ativo'}), 400
        
        bot.meta_pixel_id = pixel_id
        bot.meta_access_token = access_token
    
    # Atualizar outros campos
    bot.meta_tracking_enabled = data.get('meta_tracking_enabled', False)
    bot.meta_test_event_code = data.get('meta_test_event_code', '').strip()
    bot.meta_events_pageview = data.get('meta_events_pageview', True)
    bot.meta_events_viewcontent = data.get('meta_events_viewcontent', True)
    bot.meta_events_purchase = data.get('meta_events_purchase', True)
    bot.meta_cloaker_enabled = data.get('meta_cloaker_enabled', False)
    bot.meta_cloaker_param_value = data.get('meta_cloaker_param_value', '').strip()
    
    try:
        db.session.commit()
        logger.info(f"Configuração Meta Pixel atualizada para bot {bot_id}")
        return jsonify({
            'success': True,
            'config': {
                'meta_pixel_id': bot.meta_pixel_id,
                'meta_tracking_enabled': bot.meta_tracking_enabled
            }
        })
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao atualizar configuração Meta Pixel: {e}")
        return jsonify({'error': 'Erro ao atualizar Meta Pixel'}), 500


@dashboard_bp.route('/api/bots', methods=['GET'])
@login_required
def api_get_bots():
    """Retorna lista de bots do usuário (JSON) - V3: Batch GROUP BY"""
    from sqlalchemy import func
    from internal_logic.core.models import BotUser, Payment
    
    bots = Bot.query.filter_by(user_id=current_user.id, is_active=True).limit(200).all()
    bot_ids = [b.id for b in bots]
    
    user_count_rows = db.session.query(
        BotUser.bot_id,
        func.count(func.distinct(BotUser.telegram_user_id)).label('total_users')
    ).filter(
        BotUser.bot_id.in_(bot_ids),
        BotUser.archived == False
    ).group_by(BotUser.bot_id).all()
    user_count_map = {row.bot_id: row.total_users for row in user_count_rows}
    
    # Batch 2: stats de pagamento por bot
    payment_stats_rows = db.session.query(
        Payment.bot_id,
        func.count(Payment.id).filter(Payment.status == 'paid').label('total_sales'),
        func.coalesce(func.sum(Payment.amount).filter(Payment.status == 'paid'), 0).label('total_revenue'),
        func.count(Payment.id).filter(Payment.status == 'pending').label('pending_sales')
    ).filter(
        Payment.bot_id.in_(bot_ids)
    ).group_by(Payment.bot_id).all()
    pay_stats_map = {row.bot_id: row for row in payment_stats_rows}
    
    bots_list = []
    for bot in bots:
        s = pay_stats_map.get(bot.id)
        bots_list.append({
            'id': bot.id,
            'name': bot.name,
            'username': getattr(bot, 'username', ''),
            'is_running': getattr(bot, 'is_running', False),
            'is_active': getattr(bot, 'is_active', True),
            'total_users': user_count_map.get(bot.id, 0),
            'total_sales': s.total_sales if s else 0,
            'total_revenue': float(s.total_revenue) if s else 0.0,
            'pending_sales': s.pending_sales if s else 0,
            'created_at': bot.created_at.isoformat() if bot.created_at else None,
            'token': bot.token[:10] + '...' if bot.token else None
        })
    
    return jsonify(bots_list)


@dashboard_bp.route('/api/bots', methods=['POST'])
@login_required
@csrf.exempt
def api_create_bot():
    """Cria um novo bot via API"""
    data = request.get_json()
    
    token = data.get('token', '').strip()
    name = data.get('name', 'Novo Bot').strip()
    
    if not token:
        return jsonify({'error': 'Token é obrigatório'}), 400
    
    try:
        # Verificar se token já existe
        existing = Bot.query.filter_by(token=token).first()
        if existing:
            return jsonify({'error': 'Este token já está em uso'}), 400
        
        bot = Bot(
            user_id=current_user.id,
            name=name,
            token=token,
            is_active=True,
            is_running=False
        )
        
        db.session.add(bot)
        db.session.commit()
        
        # 🔥 CRÍTICO: Enfileirar sincronização do webhook no RQ
        # Garante que o bot está sempre online recebendo mensagens
        try:
            from tasks_async import task_queue
            from internal_logic.tasks.telegram_tasks import task_sync_single_webhook
            
            if task_queue:
                task_queue.enqueue(task_sync_single_webhook, bot.id)
                logger.info(f"📥 Webhook sync enfileirado para bot {bot.id}")
        except Exception as queue_error:
            logger.warning(f"⚠️ Falha ao enfileirar webhook sync (não crítico): {queue_error}")
        
        logger.info(f"Bot criado via API: {bot.name} (ID: {bot.id}) por {current_user.email}")
        
        return jsonify({
            'success': True,
            'bot': {
                'id': bot.id,
                'name': bot.name,
                'username': bot.username if hasattr(bot, 'username') else None,
                'is_running': bot.is_running,
                'is_active': bot.is_active
            }
        }), 201
        
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao criar bot: {e}")
        return jsonify({'error': 'Erro ao criar bot'}), 500


@dashboard_bp.route('/api/bots/<int:bot_id>', methods=['DELETE'])
@login_required
@csrf.exempt
def api_delete_bot(bot_id):
    """Deleta um bot via API"""
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    
    try:
        db.session.delete(bot)
        db.session.commit()
        
        logger.info(f"Bot deletado via API: {bot_id} por {current_user.email}")
        return jsonify({'success': True, 'message': 'Bot deletado com sucesso'})
        
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao deletar bot: {e}")
        return jsonify({'error': 'Erro ao deletar bot'}), 500


@dashboard_bp.route('/api/bots/<int:bot_id>/duplicate', methods=['POST'])
@login_required
@csrf.exempt
def api_duplicate_bot(bot_id):
    """Duplica um bot existente"""
    source_bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    
    data = request.get_json()
    new_token = data.get('token', '').strip()
    new_name = data.get('name', f"{source_bot.name} (Cópia)").strip()
    
    if not new_token:
        return jsonify({'error': 'Token do novo bot é obrigatório'}), 400
    
    try:
        # Verificar se token já existe
        existing = Bot.query.filter_by(token=new_token).first()
        if existing:
            return jsonify({'error': 'Este token já está em uso'}), 400
        
        # Criar novo bot copiando configurações do original
        new_bot = Bot(
            user_id=current_user.id,
            name=new_name,
            token=new_token,
            is_active=True,
            is_running=False,
            # Copiar configurações relevantes
            welcome_message=source_bot.welcome_message if hasattr(source_bot, 'welcome_message') else None,
            gateway_id=source_bot.gateway_id if hasattr(source_bot, 'gateway_id') else None,
            products_config=source_bot.products_config if hasattr(source_bot, 'products_config') else None
        )
        
        db.session.add(new_bot)
        db.session.commit()
        
        logger.info(f"Bot duplicado via API: {source_bot.id} -> {new_bot.id} por {current_user.email}")
        
        return jsonify({
            'success': True,
            'bot': {
                'id': new_bot.id,
                'name': new_bot.name,
                'username': new_bot.username if hasattr(new_bot, 'username') else None,
                'is_running': new_bot.is_running,
                'is_active': new_bot.is_active
            }
        })
        
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao duplicar bot: {e}")
        return jsonify({'error': 'Erro ao duplicar bot'}), 500


@dashboard_bp.route('/api/bots/<int:bot_id>/export', methods=['GET'])
@login_required
def api_export_bot(bot_id):
    """Exporta configuração de um bot"""
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    
    export_data = {
        'name': bot.name,
        'welcome_message': getattr(bot, 'welcome_message', None),
        'products_config': getattr(bot, 'products_config', None),
        'gateway_id': getattr(bot, 'gateway_id', None),
        'meta_pixel_id': getattr(bot, 'meta_pixel_id', None),
        'meta_tracking_enabled': getattr(bot, 'meta_tracking_enabled', False),
        'exported_at': datetime.now().isoformat()
    }
    
    return jsonify({'success': True, 'export': export_data})


@dashboard_bp.route('/api/bots/verify-status', methods=['POST'])
@login_required
@csrf.exempt
def api_verify_bots_status():
    """Verifica status atual dos bots no Telegram"""
    from bot_manager import BotManager
    
    bots = Bot.query.filter_by(user_id=current_user.id).limit(200).all()
    bots_status = []
    for bot in bots:
        status = {
            'id': bot.id,
            'is_running': bot.is_running if hasattr(bot, 'is_running') else False,
            'manually_disabled': getattr(bot, 'manually_disabled', False),
            'sources': ['database']
        }
        bots_status.append(status)
    
    return jsonify({'success': True, 'bots': bots_status})


@dashboard_bp.route('/bots/<int:bot_id>/config')
@login_required
def bot_config_page(bot_id):
    """Página de configuração do bot"""
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    return render_template('bot_config.html', bot=bot)


@dashboard_bp.route('/bots/<int:bot_id>/flow-editor')
@login_required
def flow_editor_page(bot_id):
    """Editor de fluxo visual standalone (Drawflow)"""
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    # 🔥 FIX 500: render_template retorna str — precisa de make_response
    # antes de setar headers anti-cache.
    resp = make_response(render_template('flow_editor.html', bot=bot))
    # 🔥 ANTI-CACHE: impede navegador/proxy servirem HTML velho do editor
    # (causa raiz de "bug fantasma" apos deploys: pagina antiga em memoria)
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    resp.headers['Pragma'] = 'no-cache'
    resp.headers['X-Flow-Build'] = '49b9ce2'
    return resp


# ============================================================================
# BOT CONFIGURATION APIs (Lazy Loading + Auto-Cura)
# ============================================================================

@dashboard_bp.route('/api/bots/<int:bot_id>/config', methods=['GET'])
@login_required
def get_bot_config(bot_id):
    """Obtém configuração de um bot com Lazy Loading"""
    try:
        logger.info(f"🔍 Buscando config do bot {bot_id}...")
        bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
        logger.info(f"✅ Bot encontrado: {bot.name}")
        
        # ✅ LAZY LOADING: Se não tiver config, cria automaticamente
        if not bot.config:
            logger.warning(f"⚠️ Bot {bot_id} não tem config, criando nova...")
            config = BotConfig(bot_id=bot.id)
            db.session.add(config)
            db.session.commit()
            db.session.refresh(config)
            logger.info(f"✅ Config nova criada para bot {bot_id}")
        else:
            logger.info(f"✅ Config existente encontrada (ID: {bot.config.id})")
        
        config_dict = bot.config.to_dict()
        logger.info(f"📦 Config serializado com sucesso")
        logger.info(f"   - welcome_message: {len(config_dict.get('welcome_message', ''))} chars")
        logger.info(f"   - main_buttons: {len(config_dict.get('main_buttons', []))} botões")
        logger.info(f"   - downsells: {len(config_dict.get('downsells', []))} downsells")
        logger.info(f"   - upsells: {len(config_dict.get('upsells', []))} upsells")
        
        # ✅ METADADOS ADICIONAIS: Verificar Meta Pixel do pool
        pool_bot = PoolBot.query.filter_by(bot_id=bot.id).first()
        has_meta_pixel = False
        pool_name = None
        if pool_bot and pool_bot.pool:
            pool = pool_bot.pool
            has_meta_pixel = pool.meta_tracking_enabled and pool.meta_pixel_id and pool.meta_access_token
            pool_name = pool.name
        
        config_dict['has_meta_pixel'] = has_meta_pixel
        config_dict['pool_name'] = pool_name
        
        logger.info(f"   - Meta Pixel ativo: {'✅ Sim' if has_meta_pixel else '❌ Não'} (Pool: {pool_name or 'N/A'})")
        
        return jsonify(config_dict)
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao buscar config do bot {bot_id}: {e}", exc_info=True)
        return jsonify({'error': 'Erro interno ao carregar configuração'}), 500


@dashboard_bp.route('/api/bots/<int:bot_id>/config', methods=['PUT'])
@login_required
@csrf.exempt
def update_bot_config(bot_id):
    """Atualiza configuração de um bot com validações Poka-Yoke"""
    logger.info(f"🔄 Iniciando atualização de config para bot {bot_id}")
    
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    raw_data = request.get_json() or {}
    
    # ✅ CORREÇÃO CRÍTICA: NÃO sanitizar welcome_message - preservar emojis
    data = raw_data.copy() if isinstance(raw_data, dict) else {}
    
    # Sanitizar apenas outros campos (não welcome_message)
    if 'welcome_message' in raw_data:
        data['welcome_message'] = raw_data['welcome_message']  # Preserva emojis!
    
    logger.info(f"📊 Dados recebidos: {list(data.keys())}")
    
    # ✅ LAZY LOADING: Cria config se não existir
    if not bot.config:
        logger.info(f"📝 Criando nova configuração para bot {bot_id}")
        config = BotConfig(bot_id=bot.id)
        db.session.add(config)
    else:
        logger.info(f"📝 Atualizando configuração existente para bot {bot_id}")
        config = bot.config
    
    try:
        # === CAMPOS ATUALIZÁVEIS ===
        
        # 1. Mensagem de boas-vindas
        if 'welcome_message' in data:
            config.welcome_message = data['welcome_message']
        
        # 2. Mídia de boas-vindas
        if 'welcome_media_url' in data:
            config.welcome_media_url = data['welcome_media_url']
        if 'welcome_media_type' in data:
            config.welcome_media_type = data['welcome_media_type']
        if 'welcome_audio_enabled' in data:
            config.welcome_audio_enabled = bool(data['welcome_audio_enabled'])
        if 'welcome_audio_url' in data:
            config.welcome_audio_url = data['welcome_audio_url']
        
        # 3. Botões principais com validação Poka-Yoke
        if 'main_buttons' in data:
            main_buttons = data['main_buttons']
            # ✅ VALIDAÇÃO: Tratar None como array vazio
            if main_buttons is None:
                main_buttons = []
            # ✅ NORMALIZAÇÃO: Preencher campos vazios em order bumps habilitados
            for button in main_buttons:
                if isinstance(button, dict):
                    for bump in button.get('order_bumps', []):
                        if isinstance(bump, dict) and bump.get('enabled'):
                            if not bump.get('description', '').strip():
                                bump['description'] = 'Oferta Exclusiva'
                            if not bump.get('message', '').strip():
                                bump['message'] = 'Aproveite esta oferta especial!'
                    # ✅ VALIDAÇÃO: Impedir preços negativos
                    if 'price' in button:
                        try:
                            price = float(button['price'])
                            if price < 0:
                                logger.warning(f"⚠️ Preço negativo detectado: {price} -> ajustando para 0")
                                button['price'] = 0
                        except (ValueError, TypeError):
                            logger.warning(f"⚠️ Preço inválido detectado: {button['price']} -> ajustando para 0")
                            button['price'] = 0
            config.set_main_buttons(main_buttons)
        
        # 4. Botões de redirecionamento
        if 'redirect_buttons' in data:
            redirect_buttons = data['redirect_buttons']
            # ✅ VALIDAÇÃO: Tratar None como array vazio
            if redirect_buttons is None:
                redirect_buttons = []
            config.set_redirect_buttons(redirect_buttons)
        
        # 5. Downsells com validação Poka-Yoke
        if 'downsells' in data:
            downsells = data['downsells']
            # ✅ VALIDAÇÃO: Tratar None como array vazio
            if downsells is None:
                downsells = []
            config.set_downsells(downsells)
        if 'downsells_enabled' in data:
            config.downsells_enabled = bool(data['downsells_enabled'])
        
        # 6. Upsells com validação Poka-Yoke
        if 'upsells' in data:
            upsells = data['upsells']
            # ✅ VALIDAÇÃO: Tratar None como array vazio
            if upsells is None:
                upsells = []
            # ✅ VALIDAÇÃO: Impedir preços negativos nos upsells
            for upsell in upsells:
                if isinstance(upsell, dict) and 'price' in upsell:
                    try:
                        price = float(upsell['price'])
                        if price < 0:
                            logger.warning(f"⚠️ Preço de upsell negativo: {price} -> ajustando para 0")
                            upsell['price'] = 0
                    except (ValueError, TypeError):
                        logger.warning(f"⚠️ Preço de upsell inválido: {upsell['price']} -> ajustando para 0")
                        upsell['price'] = 0
            config.set_upsells(upsells)
        if 'upsells_enabled' in data:
            config.upsells_enabled = bool(data['upsells_enabled'])
        
        # 7. Link de acesso
        if 'access_link' in data:
            config.access_link = data['access_link']
        
        # 8. Mensagens personalizadas
        if 'success_message' in data:
            config.success_message = data['success_message']
        if 'pending_message' in data:
            config.pending_message = data['pending_message']
        
        # 9. Fluxo visual
        if 'flow_enabled' in data:
            config.flow_enabled = bool(data['flow_enabled'])
        if 'flow_steps' in data:
            flow_steps = data['flow_steps']
            # ✅ VALIDAÇÃO: Tratar None como array vazio
            if flow_steps is None:
                flow_steps = []
            config.set_flow_steps(flow_steps)
        if 'flow_start_step_id' in data:
            config.flow_start_step_id = data['flow_start_step_id']

        # 10. Atendimento IA (chave criptografada pelo modelo)
        if any(k in data for k in ('ai_enabled', 'ai_base_url', 'ai_bot_id', 'ai_api_key')):
            from internal_logic.services.atendimento_ia_service import apply_config_fields
            apply_config_fields(config, data)

        # Salvar alterações
        db.session.commit()
        logger.info(f"✅ Configuração do bot {bot_id} atualizada com sucesso")
        
        # Retornar configuração atualizada
        updated_config = config.to_dict()

        # ✅ INVALIDAR/REFRESCAR CACHES DE FLUXO (ADITIVO):
        # O Flow Editor grava apenas no DB. Sem isto, o runtime pode servir
        # config obsoleta de gb:{user}:bots:active e ponteiros/snapshots velhos,
        # travando o bot (ex: texto sem step ativo -> no-op silencioso).
        # Falhas aqui NUNCA devem quebrar o save.
        try:
            import json as _json
            from internal_logic.core.redis_manager import get_redis_connection
            _rc = get_redis_connection()
            if _rc:
                _owner_id = bot.user_id
                _active_hash = f"gb:{_owner_id}:bots:active"
                try:
                    _raw = _rc.hget(_active_hash, str(bot_id))
                    if _raw:
                        _data = _json.loads(_raw)
                        _data['config'] = updated_config
                        _rc.hset(_active_hash, str(bot_id), _json.dumps(_data, default=str))
                        logger.info(f"🔄 Cache de config (bots:active) do bot {bot_id} refrescado")
                except Exception as _hash_err:
                    logger.warning(f"⚠️ Falha ao refrescar cache bots:active do bot {bot_id}: {_hash_err}")

                _patterns = (
                    f"flow_snapshot:{bot_id}:*",
                    f"flow_step_timestamp:{bot_id}:*",
                    f"lock:flow_step:{bot_id}:*",
                    f"gb:*:flow_current_step:{bot_id}:*",
                )
                _deleted = 0
                for _pat in _patterns:
                    try:
                        for _k in _rc.scan_iter(match=_pat, count=500):
                            _rc.delete(_k)
                            _deleted += 1
                    except Exception as _scan_err:
                        logger.warning(f"⚠️ Falha ao varrer {_pat}: {_scan_err}")
                if _deleted:
                    logger.info(f"🧹 {_deleted} chave(s) de estado de fluxo do bot {bot_id} invalidadas")
        except Exception as _inv_err:
            logger.warning(f"⚠️ Falha ao invalidar caches de fluxo do bot {bot_id}: {_inv_err}")

        # Adicionar metadados novamente
        pool_bot = PoolBot.query.filter_by(bot_id=bot.id).first()
        has_meta_pixel = False
        pool_name = None
        if pool_bot and pool_bot.pool:
            pool = pool_bot.pool
            has_meta_pixel = pool.meta_tracking_enabled and pool.meta_pixel_id and pool.meta_access_token
            pool_name = pool.name
        
        updated_config['has_meta_pixel'] = has_meta_pixel
        updated_config['pool_name'] = pool_name
        
        return jsonify(updated_config)
        
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao atualizar config do bot {bot_id}: {e}", exc_info=True)
        return jsonify({'error': 'Erro ao atualizar configuração'}), 500


@dashboard_bp.route('/api/bots/<int:bot_id>/ai-health', methods=['GET'])
@login_required
def api_bot_ai_health(bot_id):
    """Indicador online/offline do Atendimento IA (sem expor a chave)."""
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    try:
        from internal_logic.services.atendimento_ia_service import (
            ai_health_payload,
            build_config,
        )
        cfg = None
        if bot.config:
            cfg = build_config({
                'ai_enabled': bot.config.ai_enabled,
                'ai_base_url': bot.config.ai_base_url,
                'ai_bot_id': bot.config.ai_bot_id,
                'ai_api_key': bot.config.ai_api_key,
            })
        return jsonify(ai_health_payload(cfg))
    except Exception as exc:
        logger.warning(f'⚠️ Falha ao consultar saúde IA do bot {bot_id}: {exc}')
        return jsonify({'online': False, 'status': 'error', 'detail': str(exc)}), 200


@dashboard_bp.route('/api/notification-settings', methods=['GET'])
@login_required
def api_get_notification_settings():
    """Retorna configurações de notificação do usuário"""
    # Verificar se existe tabela de configurações de notificação
    try:
        from internal_logic.core.models import NotificationSettings
        settings = NotificationSettings.query.filter_by(user_id=current_user.id).first()
        
        if not settings:
            # Retornar defaults
            return jsonify({
                'notify_approved_sales': True,
                'notify_pending_sales': False,
                'user_id': current_user.id
            })
        
        return jsonify({
            'notify_approved_sales': getattr(settings, 'notify_approved_sales', True),
            'notify_pending_sales': getattr(settings, 'notify_pending_sales', False),
            'user_id': current_user.id
        })
        
    except Exception as e:
        # Se tabela não existir, retornar defaults
        logger.warning(f"NotificationSettings não disponível: {e}")
        return jsonify({
            'notify_approved_sales': True,
            'notify_pending_sales': False,
            'user_id': current_user.id
        })


@dashboard_bp.route('/api/notification-settings', methods=['PUT'])
@login_required
@csrf.exempt
def api_update_notification_settings():
    """Atualiza configurações de notificação do usuário"""
    data = request.get_json()
    
    try:
        from internal_logic.core.models import NotificationSettings
        
        settings = NotificationSettings.query.filter_by(user_id=current_user.id).first()
        
        if not settings:
            settings = NotificationSettings(user_id=current_user.id)
            db.session.add(settings)
        
        settings.notify_approved_sales = data.get('notify_approved_sales', True)
        settings.notify_pending_sales = data.get('notify_pending_sales', False)
        
        db.session.commit()
        
        logger.info(f"Configurações de notificação atualizadas para {current_user.email}")
        
        return jsonify({
            'success': True,
            'notify_approved_sales': settings.notify_approved_sales,
            'notify_pending_sales': settings.notify_pending_sales
        })
        
    except Exception as e:
        db.session.rollback()
        logger.warning(f"Erro ao atualizar NotificationSettings: {e}")
        # Retornar sucesso mesmo se tabela não existir (modo degradado)
        return jsonify({
            'success': True,
            'notify_approved_sales': data.get('notify_approved_sales', True),
            'notify_pending_sales': data.get('notify_pending_sales', False),
            'note': 'Modo degradado - configurações não persistidas'
        })


# ============================================================================
# REMARKETING CAMPAIGNS APIs (Resgatadas da migração)
# ============================================================================

@dashboard_bp.route('/api/bots/<int:bot_id>/remarketing/campaigns', methods=['GET'])
@login_required
def api_get_remarketing_campaigns(bot_id):
    """Retorna campanhas de remarketing de um bot"""
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    
    try:
        from internal_logic.core.models import RemarketingCampaign
        campaigns = RemarketingCampaign.query.filter_by(bot_id=bot_id).order_by(RemarketingCampaign.created_at.desc()).limit(100).all()
        
        campaigns_data = []
        for campaign in campaigns:
            # Usar to_dict() se disponível, senão mapear campos manualmente
            if hasattr(campaign, 'to_dict'):
                campaign_dict = campaign.to_dict()
            else:
                # Mapeamento manual com campos REAIS do modelo
                campaign_dict = {
                    'id': campaign.id,
                    'bot_id': campaign.bot_id,
                    'name': campaign.name,
                    'message': campaign.message,
                    'status': campaign.status,
                    'target_audience': campaign.target_audience,
                    'total_targets': campaign.total_targets,
                    'total_sent': campaign.total_sent,
                    'total_clicks': campaign.total_clicks,
                    'total_sales': campaign.total_sales,
                    'revenue_generated': float(campaign.revenue_generated or 0),
                    'conversion_rate': campaign.conversion_rate,
                    'click_conversion_rate': campaign.click_conversion_rate,
                    'created_at': campaign.created_at.isoformat() if campaign.created_at else None,
                    'scheduled_at': campaign.scheduled_at.isoformat() if campaign.scheduled_at else None,
                    'started_at': campaign.started_at.isoformat() if campaign.started_at else None,
                    'completed_at': campaign.completed_at.isoformat() if campaign.completed_at else None
                }
            campaigns_data.append(campaign_dict)
        
        return jsonify(campaigns_data)
        
    except Exception as e:
        logger.error(f"Erro ao carregar campanhas: {e}")
        return jsonify([])


@dashboard_bp.route('/api/bots/<int:bot_id>/remarketing/campaigns', methods=['POST'])
@login_required
@csrf.exempt
def api_create_remarketing_campaign(bot_id):
    """Cria nova campanha de remarketing"""
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    
    data = request.get_json()
    
    name = data.get('name', '').strip()
    message = data.get('message', '').strip()
    target_audience = data.get('target_audience', data.get('segment', 'all_users'))
    
    if not name or not message:
        return jsonify({'error': 'Nome e mensagem são obrigatórios'}), 400
    
    try:
        from internal_logic.core.models import RemarketingCampaign
        from datetime import datetime
        
        campaign = RemarketingCampaign(
            bot_id=bot_id,
            name=name,
            message=message,
            target_audience=target_audience,
            status='draft',
            scheduled_at=datetime.now()
        )
        
        db.session.add(campaign)
        db.session.commit()
        
        logger.info(f"Campanha criada: {name} para bot {bot_id}")
        
        return jsonify({
            'success': True,
            'campaign': {
                'id': campaign.id,
                'name': campaign.name,
                'message': campaign.message,
                'target_audience': campaign.target_audience,
                'status': campaign.status,
                'created_at': campaign.created_at.isoformat() if campaign.created_at else None
            }
        }), 201
        
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao criar campanha: {e}")
        return jsonify({'error': 'Erro ao criar campanha'}), 500


@dashboard_bp.route('/api/gateways', methods=['GET'])
@login_required
def api_get_gateways():
    """Retorna todos os gateways do usuário atual"""
    try:
        gateways = Gateway.query.filter_by(user_id=current_user.id).limit(50).all()
        
        gateways_data = []
        for gateway in gateways:
            # FIX: Handle decryption errors gracefully - return empty strings on failure
            api_key_masked = None
            try:
                if gateway.api_key:
                    api_key_masked = f"****{gateway.api_key[-4:]}" if len(gateway.api_key) > 4 else "****"
            except Exception as decrypt_error:
                # Log warning but keep gateway in list with empty credentials
                logger.warning(f"⚠️ Erro de descriptografia no gateway {gateway.id} ({gateway.gateway_type}): {decrypt_error}")
                logger.warning(f"   O gateway será exibido para reconfiguração em /settings")
                api_key_masked = None
            
            gateways_data.append({
                'id': gateway.id,
                'gateway_type': gateway.gateway_type,
                'store_id': gateway.store_id,
                'producer_hash': gateway.producer_hash,
                'is_active': gateway.is_active,
                'is_verified': gateway.is_verified,
                'api_key_masked': api_key_masked,
                'split_percentage': gateway.split_percentage,
                'total_transactions': gateway.total_transactions,
                'successful_transactions': gateway.successful_transactions,
                'created_at': gateway.created_at.isoformat() if gateway.created_at else None,
                'verified_at': gateway.verified_at.isoformat() if gateway.verified_at else None
            })
        
        return jsonify(gateways_data)
        
    except Exception as e:
        logger.error(f"Erro ao carregar gateways: {e}")
        return jsonify({'error': 'Erro ao carregar gateways'}), 500


@dashboard_bp.route('/api/gateways', methods=['POST'])
@login_required
@csrf.exempt
def api_create_gateway():
    """Cria um novo gateway de pagamento com validação oficial e reload de workers"""
    data = request.get_json()
    
    gateway_type = data.get('gateway_type', '').strip().lower()
    api_key = data.get('api_key', '').strip()
    client_secret = data.get('client_secret', '').strip()
    store_id = data.get('store_id', '').strip()
    
    if not gateway_type:
        return jsonify({'error': 'Tipo de gateway é obrigatório'}), 400
    
    try:
        # Criar novo gateway
        gateway = Gateway(
            user_id=current_user.id,
            gateway_type=gateway_type,
            store_id=store_id,
            is_active=False,  # Só ativa após verificação
            is_verified=False,
            split_percentage=2.0  # Padrão 2%
        )
        
        # Definir credenciais (serão criptografadas automaticamente pelos setters)
        if api_key:
            gateway.api_key = api_key
        if client_secret:
            gateway.client_secret = client_secret
        
        # Campos específicos por gateway
        if gateway_type == 'paradise':
            gateway._product_hash = data.get('product_hash', '').strip()
            gateway._offer_hash = data.get('offer_hash', '').strip()
        elif gateway_type == 'hoopay':
            gateway._organization_id = data.get('organization_id', '').strip()
        elif gateway_type == 'wiinpay':
            gateway._split_user_id = data.get('split_user_id', '').strip()
        elif gateway_type == 'atomo':
            gateway.producer_hash = data.get('producer_hash', '').strip()
        
        # ✅ REGRA 1: MONOPÓLIO - Desativar outros gateways do usuário
        Gateway.query.filter(
            Gateway.user_id == current_user.id,
            Gateway.id != gateway.id
        ).update({'is_active': False})
        
        db.session.add(gateway)
        db.session.commit()
        
        # ✅ REGRA 2: TESTE REAL DA API via gateway service
        from internal_logic.services.payment_gateway import verify_gateway
        
        # ✅ FIX: GRAVAR DADOS NOVOS NO BANCO ANTES DE TESTAR (evita persistir dados corrompidos antigos)
        credentials = {
            'api_key': data.get('api_key', gateway.api_key),
            'client_id': data.get('client_id', gateway.client_id),
            'client_secret': data.get('client_secret', gateway.client_secret),
            'product_hash': data.get('product_hash', gateway.product_hash),
            'offer_hash': data.get('offer_hash', gateway.offer_hash),
            'store_id': data.get('store_id', gateway.store_id),
            'producer_hash': data.get('producer_hash', gateway.producer_hash),
            'organization_id': data.get('organization_id', gateway.organization_id),
            'split_user_id': data.get('split_user_id', gateway.split_user_id)
        }
        
        is_valid = verify_gateway(gateway.gateway_type, credentials)
        gateway.is_verified = is_valid
        gateway.is_active = is_valid
        gateway.last_error = None if is_valid else 'Credenciais inválidas na verificação oficial'
        
        db.session.commit()
        
        logger.info(f"Gateway criado e verificado: {gateway_type} (ID: {gateway.id}, Válido: {is_valid}) por {current_user.email}")
        
        # ✅ REGRA 3: RECARREGAR WORKERS
        try:
            from internal_logic.core.extensions import reload_user_bots_config
            reload_user_bots_config(current_user.id)
            logger.info(f"Bots recarregados para usuário {current_user.id}")
        except Exception as reload_error:
            logger.error(f"Erro ao recarregar bots: {reload_error}")
        
        # ✅ REGRA 4: CONTRATO FRONTEND com to_dict() + error key para compatibilidade
        if not is_valid:
            return jsonify({
                'success': False,
                'error': gateway.last_error or 'Falha na verificação da API',
                'gateway': gateway.to_dict()
            }), 400
        
        return jsonify({
            'success': True,
            'gateway': gateway.to_dict(),
            'message': 'Gateway configurado com sucesso'
        }), 200
        
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao criar gateway: {e}", exc_info=True)
        return jsonify({'success': False, 'error': 'Erro ao criar gateway'}), 500


@dashboard_bp.route('/api/gateways/<int:gateway_id>', methods=['DELETE'])
@login_required
@csrf.exempt
def api_delete_gateway(gateway_id):
    """Deleta um gateway de pagamento"""
    gateway = Gateway.query.filter_by(id=gateway_id, user_id=current_user.id).first_or_404()
    
    try:
        db.session.delete(gateway)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Gateway removido com sucesso'})
        
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao deletar gateway: {e}")
        return jsonify({'error': 'Erro ao deletar gateway'}), 500


@dashboard_bp.route('/api/gateways/<int:gateway_id>', methods=['PUT'])
@login_required
@csrf.exempt
def api_update_gateway(gateway_id):
    """
    Atualiza credenciais de um gateway e ativa via verificação oficial do bot_manager.
    RESTAURADO: 4 regras de negócio legadas (monopoly, API test, worker reload, to_dict)
    """
    gateway = Gateway.query.filter_by(id=gateway_id, user_id=current_user.id).first_or_404()
    data = request.get_json()
    
    try:
        # Atualizar campos básicos
        api_key = data.get('api_key', '').strip()
        client_secret = data.get('client_secret', '').strip()
        store_id = data.get('store_id', '').strip()
        product_hash = data.get('product_hash', '').strip()
        offer_hash = data.get('offer_hash', '').strip()
        
        # Atualizar credenciais (serão criptografadas automaticamente)
        if api_key:
            gateway.api_key = api_key
        if client_secret:
            gateway.client_secret = client_secret
        if store_id:
            gateway.store_id = store_id
        
        # Campos específicos por gateway
        if gateway.gateway_type == 'paradise':
            if product_hash:
                gateway._product_hash = product_hash
            if offer_hash:
                gateway._offer_hash = offer_hash
        elif gateway.gateway_type == 'wiinpay':
            pass  # WiinPay não tem campos extras editáveis
        elif gateway.gateway_type == 'atomopay':
            if product_hash:
                gateway.producer_hash = product_hash
        
        # ✅ REGRA 1: MONOPÓLIO - Desativar outros gateways do usuário
        Gateway.query.filter(
            Gateway.user_id == current_user.id,
            Gateway.id != gateway_id
        ).update({'is_active': False})
        
        # ✅ REGRA 2: TESTE REAL DA API via gateway service
        from internal_logic.services.payment_gateway import verify_gateway
        
        # ✅ FIX: Usar valores do payload primeiro (evita descriptografia de dados antigos corrompidos)
        credentials = {
            'api_key': data.get('api_key', gateway.api_key),
            'client_secret': data.get('client_secret', gateway.client_secret),
            'product_hash': data.get('product_hash', gateway.product_hash),
            'offer_hash': data.get('offer_hash', gateway.offer_hash),
            'store_id': data.get('store_id', gateway.store_id),
            'producer_hash': data.get('producer_hash', gateway.producer_hash),
            'organization_id': data.get('organization_id', gateway.organization_id),
            'split_user_id': data.get('split_user_id', gateway.split_user_id)
        }
        
        is_valid = verify_gateway(gateway.gateway_type, credentials)
        gateway.is_verified = is_valid
        gateway.is_active = is_valid
        gateway.last_error = None if is_valid else 'Credenciais inválidas na verificação oficial'
        
        db.session.commit()
        
        logger.info(f"Gateway atualizado e verificado: {gateway.gateway_type} (ID: {gateway_id}, Válido: {is_valid})")
        
        # ✅ REGRA 3: RECARREGAR WORKERS
        try:
            from internal_logic.core.extensions import reload_user_bots_config
            reload_user_bots_config(current_user.id)
            logger.info(f"Bots recarregados para usuário {current_user.id}")
        except Exception as reload_error:
            logger.error(f"Erro ao recarregar bots: {reload_error}")
        
        # ✅ REGRA 4: CONTRATO FRONTEND com to_dict() + error key para compatibilidade
        if not is_valid:
            return jsonify({
                'success': False,
                'error': gateway.last_error or 'Falha na verificação da API',
                'gateway': gateway.to_dict()
            }), 400
        
        return jsonify({
            'success': True,
            'gateway': gateway.to_dict(),
            'message': 'Gateway atualizado com sucesso'
        }), 200
        
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao atualizar gateway {gateway_id}: {e}", exc_info=True)
        return jsonify({'success': False, 'error': 'Erro ao atualizar gateway'}), 500


@dashboard_bp.route('/api/gateways/<int:gateway_id>/toggle', methods=['POST'])
@login_required
@csrf.exempt
def api_toggle_gateway(gateway_id):
    gateway = Gateway.query.filter_by(id=gateway_id, user_id=current_user.id).first_or_404()

    if not gateway.is_verified:
        return jsonify({'error': 'Gateway precisa estar verificado para ser ativado'}), 400

    if not gateway.is_active:
        Gateway.query.filter_by(user_id=current_user.id, is_active=True).update({'is_active': False})
        gateway.is_active = True
        message = f'Gateway {gateway.gateway_type} ativado'
    else:
        gateway.is_active = False
        alt = Gateway.query.filter(
            Gateway.user_id == current_user.id,
            Gateway.id != gateway_id,
            Gateway.is_verified == True
        ).first()
        if alt:
            alt.is_active = True
            message = f'Gateway {gateway.gateway_type} desativado. Gateway {alt.gateway_type} ativado automaticamente.'
            logger.info(f"Gateway {gateway.gateway_type} desativado → {alt.gateway_type} ativado automaticamente por {current_user.email}")
        else:
            message = f'Gateway {gateway.gateway_type} desativado. Nenhum outro gateway verificado disponível - configure um para processar pagamentos.'
            logger.warning(f"Gateway {gateway.gateway_type} desativado por {current_user.email} mas NENHUM outro gateway verificado disponível")

    db.session.commit()
    logger.info(f"Gateway {gateway.gateway_type} {'ativado' if gateway.is_active else 'desativado'} por {current_user.email}")

    active_gateway = Gateway.query.filter_by(user_id=current_user.id, is_active=True).first()

    return jsonify({
        'success': True,
        'message': message,
        'is_active': gateway.is_active,
        'active_gateway': active_gateway.gateway_type if active_gateway else None,
        'warning': None if active_gateway else 'Nenhum gateway ativo - configure um para processar pagamentos'
    })


@dashboard_bp.route('/api/gateways/<int:gateway_id>/clear-credentials', methods=['POST', 'DELETE'])
@login_required
@csrf.exempt
def clear_gateway_credentials(gateway_id):
    """Limpa as credenciais de um gateway (mantém o registro, apenas apaga os dados sensíveis)"""
    gateway = Gateway.query.filter_by(id=gateway_id, user_id=current_user.id).first_or_404()
    
    try:
        # Limpar todas as credenciais sensíveis
        gateway.client_id = None
        gateway.client_secret = None
        gateway.api_key = None
        gateway.api_token = None
        gateway.offer_hash = None
        gateway.product_hash = None
        gateway.company_id = None
        gateway.split_user_id = None
        gateway.webhook_secret = None
        gateway.is_active = False
        gateway.is_verified = False
        
        db.session.commit()
        return jsonify({'success': True, 'message': 'Credenciais apagadas com sucesso'})
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao limpar credenciais do gateway {gateway_id}: {e}")
        return jsonify({'error': 'Erro ao limpar credenciais'}), 500


# ==================== API CHECK UPDATES (Polling para novos pagamentos) ====================

@dashboard_bp.route('/api/dashboard/check-updates', methods=['GET'])
@login_required
def check_dashboard_updates():
    """
    API: Verifica se há novos pagamentos (polling para notificações em tempo real)
    RESTAURADO: Com query JOIN e timezone UTC correto
    """
    try:
        from internal_logic.core.models import Payment, Bot
        from sqlalchemy import func
        import pytz
        from datetime import datetime
        
        # ============================================================================
        # TIMEZONE CORRETO: Pegar hoje em Brasília e converter para UTC (naive)
        # ============================================================================
        brasilia_tz = pytz.timezone('America/Sao_Paulo')
        utc_tz = pytz.UTC
        
        now_br = datetime.now(brasilia_tz)
        today_start_br = now_br.replace(hour=0, minute=0, second=0, microsecond=0)
        today_start_utc = today_start_br.astimezone(utc_tz).replace(tzinfo=None)
        
        last_check_timestamp = request.args.get('last_check', type=float)
        
        # Query via JOIN (arquitetura legada)
        user_bot_ids = [bot.id for bot in Bot.query.filter_by(user_id=current_user.id, is_active=True).limit(200).all()]
        
        if not user_bot_ids:
            return jsonify({
                'has_new_payments': False,
                'new_count': 0,
                'latest_payment_id': 0,
                'today_sales': 0,
                'today_revenue': 0.0
            })
        
        # Se não tem timestamp, retorna só o status
        if not last_check_timestamp:
            # Query de hoje via JOIN - INCLUINDO PENDENTES
            today_stats = db.session.query(
                func.count(Payment.id).label('sales'),
                func.coalesce(func.sum(Payment.amount), 0).label('revenue')
            ).join(Bot, Payment.bot_id == Bot.id).filter(
                Bot.user_id == current_user.id,
                Payment.status.in_(['paid', 'pending', 'waiting_payment', 'processing']),
                Payment.created_at >= today_start_utc
            ).first()
            
            latest_payment = Payment.query.join(Bot, Payment.bot_id == Bot.id).filter(
                Bot.user_id == current_user.id
            ).order_by(Payment.id.desc()).first()
            
            return jsonify({
                'has_new_payments': False,
                'new_count': 0,
                'latest_payment_id': latest_payment.id if latest_payment else 0,
                'today_sales': today_stats.sales or 0,
                'today_revenue': float(today_stats.revenue or 0.0)
            })
        
        # Último check em UTC → converter para Brasília naive (igual Payment.created_at)
        last_check_utc = datetime.utcfromtimestamp(last_check_timestamp)
        last_check_br = utc_tz.localize(last_check_utc).astimezone(brasilia_tz)
        last_check_dt = last_check_br.replace(tzinfo=None)
        
        new_payments_query = Payment.query.join(Bot, Payment.bot_id == Bot.id).filter(
            Bot.user_id == current_user.id,
            Payment.created_at > last_check_dt
        )
        
        new_count = new_payments_query.count()
        has_new = new_count > 0
        
        # Query de hoje via JOIN
        today_stats = db.session.query(
            func.count(Payment.id).label('sales'),
            func.coalesce(func.sum(Payment.amount), 0).label('revenue')
        ).join(Bot, Payment.bot_id == Bot.id).filter(
            Bot.user_id == current_user.id,
            Payment.status == 'paid',
            Payment.created_at >= today_start_utc
        ).first()
        
        latest_payment = Payment.query.join(Bot, Payment.bot_id == Bot.id).filter(
            Bot.user_id == current_user.id
        ).order_by(Payment.id.desc()).first()
        
        return jsonify({
            'has_new_payments': has_new,
            'new_count': new_count,
            'latest_payment_id': latest_payment.id if latest_payment else 0,
            'today_sales': today_stats.sales or 0,
            'today_revenue': float(today_stats.revenue or 0.0)
        })
        
    except Exception as e:
        logger.error(f"Erro ao verificar atualizações do dashboard: {e}")
        import traceback
        logger.error(traceback.format_exc())
        return jsonify({'error': 'Erro ao verificar atualizações'}), 500


@dashboard_bp.route('/api/dashboard/payments')
@login_required
def api_paginated_payments():
    """API: Paginação de pagamentos do dashboard"""
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 20, type=int)
    per_page = max(5, min(per_page, 100))
    
    user_bots = Bot.query.filter_by(user_id=current_user.id).limit(200).all()
    bot_ids = [b.id for b in user_bots]
    
    if not bot_ids:
        return jsonify({'payments': [], 'total': 0, 'pages': 1, 'page': 1})
    
    base_query = db.session.query(Payment, Bot).join(
        Bot, Payment.bot_id == Bot.id
    ).filter(Payment.bot_id.in_(bot_ids))
    
    total = base_query.count()
    pages = max(1, (total + per_page - 1) // per_page)
    
    payments = base_query.order_by(Payment.id.desc()).offset((page - 1) * per_page).limit(per_page).all()

    pools = RedirectPool.query.filter_by(user_id=current_user.id).all()
    pools_by_id = {p.id: p for p in pools}
    pools_by_pixel = {str(p.meta_pixel_id).strip(): p for p in pools if p.meta_pixel_id}

    page_bot_ids = list({bot.id for _, bot in payments})
    tg_ids = [tg for tg in (_payment_telegram_user_id(p) for p, _ in payments) if tg is not None]
    bot_user_map = {}
    if page_bot_ids and tg_ids:
        for bu in BotUser.query.filter(
            BotUser.bot_id.in_(page_bot_ids),
            db.cast(BotUser.telegram_user_id, db.String).in_(tg_ids),
        ).all():
            bot_user_map[(bu.bot_id, str(bu.telegram_user_id))] = bu

    payments_list = []
    for payment, bot in payments:
        bot_user = None
        tg = _payment_telegram_user_id(payment)
        if tg is not None:
            bot_user = bot_user_map.get((payment.bot_id, tg))

        entered_bot_at = None
        if bot_user:
            entry = bot_user.first_interaction or bot_user.click_timestamp
            entered_bot_at = entry.isoformat() if entry else None

        pool = _payment_pool(payment, pools_by_id, pools_by_pixel)

        payments_list.append({
            'id': payment.id,
            'customer_name': payment.customer_name,
            'product_name': payment.product_name,
            'amount': float(payment.amount),
            'status': payment.status,
            'created_at': payment.created_at.isoformat() if payment.created_at else None,
            'entered_bot_at': entered_bot_at,
            'pool_name': pool.name if pool else None,
            'pool_slug': pool.slug if pool else None,
            'pool_pixel_id': pool.meta_pixel_id if pool else None,
            'bot_id': bot.id,
            'bot_name': bot.name,
            'bot_username': getattr(bot, 'username', '')
        })
    
    return jsonify({
        'payments': payments_list,
        'total': total,
        'pages': pages,
        'page': page,
        'has_next': page < pages,
        'has_prev': page > 1
    })


# ==================== BOT CRUD APIs (Faltantes) ====================

@dashboard_bp.route('/api/bots/<int:bot_id>', methods=['GET'])
@login_required
def api_get_bot(bot_id):
    """Obtém detalhes completos de um bot específico"""
    from internal_logic.core.models import Bot
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    return jsonify(bot.to_dict())


@dashboard_bp.route('/api/bots/<int:bot_id>', methods=['PUT'])
@login_required
@csrf.exempt
def api_update_bot(bot_id):
    """
    Atualiza dados do bot (nome, configurações)
    NÃO atualiza token (use /api/bots/<id>/token)
    """
    from internal_logic.core.models import Bot, BotConfig
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Dados inválidos'}), 400
    
    try:
        # Atualiza nome se fornecido
        if 'name' in data:
            bot.name = data['name'].strip()
        
        # Atualiza configurações se fornecidas
        if 'config' in data:
            config = BotConfig.query.filter_by(bot_id=bot_id).first()
            if not config:
                config = BotConfig(bot_id=bot_id)
                db.session.add(config)
            
            config_data = data['config']
            if 'welcome_message' in config_data:
                config.welcome_message = config_data['welcome_message']
        
        db.session.commit()
        return jsonify({'success': True, 'message': 'Bot atualizado!', 'bot': bot.to_dict()})
        
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao atualizar bot {bot_id}: {e}")
        return jsonify({'error': 'Erro ao atualizar bot'}), 500


@dashboard_bp.route('/api/bots/<int:bot_id>/toggle', methods=['POST'])
@login_required
@csrf.exempt
def api_toggle_bot(bot_id):
    """Liga/desliga bot"""
    from internal_logic.core.models import Bot, BotConfig
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    
    try:
        if bot.is_running:
            # Parar bot
            from bot_manager import BotManager
            bot_manager = BotManager(socketio=None, user_id=current_user.id)
            bot_manager.stop_bot(bot.id)
            bot.is_running = False
            bot.manually_disabled = True
            bot.last_stopped = get_brazil_time()
            message = 'Bot parado com sucesso'
        else:
            # Iniciar bot
            from bot_manager import BotManager
            bot_manager = BotManager(socketio=None, user_id=current_user.id)
            config = BotConfig.query.filter_by(bot_id=bot.id).first()
            bot_manager.start_bot(
                bot_id=bot.id,
                token=bot.token,
                config=config.to_dict() if config else {}
            )
            bot.is_running = True
            bot.manually_disabled = False
            bot.last_started = get_brazil_time()
            bot.last_error = None
            message = 'Bot iniciado com sucesso'
        
        db.session.commit()
        return jsonify({'success': True, 'message': message, 'is_running': bot.is_running})
        
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao toggle bot {bot_id}: {e}")
        return jsonify({'success': False, 'error': 'Erro ao alternar bot'}), 400


@dashboard_bp.route('/api/bots/<int:bot_id>/test-connection', methods=['POST'])
@login_required
@csrf.exempt
def api_test_bot_connection(bot_id):
    """Testa conexão do bot com a API do Telegram"""
    from internal_logic.core.models import Bot
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    
    try:
        from bot_manager import BotManager
        bot_manager = BotManager(socketio=None, user_id=current_user.id)
        result = bot_manager.validate_token(bot.token)
        
        return jsonify({
            'success': True,
            'valid': True,
            'bot_info': result.get('bot_info', {})
        })
        
    except Exception as e:
        logger.error(f"Erro ao testar conexão do bot {bot_id}: {e}")
        return jsonify({'success': False, 'valid': False, 'error': 'Erro ao testar conexão'}), 400


@dashboard_bp.route('/api/bots/<int:bot_id>/token', methods=['PUT'])
@login_required
@csrf.exempt
def api_update_bot_token(bot_id):
    """
    Atualiza token do bot (V2 - AUTO-STOP)
    
    FUNCIONALIDADES:
    - Para bot automaticamente antes de trocar token
    - Valida novo token com Telegram
    - Arquiva usuários do token antigo
    - Preserva faturamento histórico
    """
    from internal_logic.core.models import Bot, BotConfig, BotUser
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    
    data = request.get_json()
    new_token = data.get('token', '').strip()
    
    if not new_token:
        return jsonify({'error': 'Token é obrigatório'}), 400
    
    if new_token == bot.token:
        return jsonify({'error': 'Este token já está em uso neste bot'}), 400
    
    if Bot.query.filter(Bot.token == new_token, Bot.id != bot_id).first():
        return jsonify({'error': 'Este token já está cadastrado em outro bot'}), 400
    
    try:
        from bot_manager import BotManager
        bot_manager = BotManager(socketio=None, user_id=current_user.id)
        
        # AUTO-STOP
        was_running = bot.is_running
        if was_running:
            try:
                bot_manager.stop_bot(bot_id)
            except Exception as e:
                logger.warning(f"⚠️ Erro ao parar bot: {e}")
            
            bot.is_running = False
            bot.last_stopped = get_brazil_time()
            db.session.commit()
        
        validation_result = bot_manager.validate_token(new_token)
        bot_info = validation_result.get('bot_info')
        
        # Preserva dados financeiros
        preserved_sales = bot.total_sales
        preserved_revenue = bot.total_revenue
        
        # Atualiza dados do bot
        bot.token = new_token
        bot.username = bot_info.get('username')
        bot.name = bot_info.get('first_name', bot.name)
        bot.bot_id = str(bot_info.get('id'))
        bot.is_running = False
        bot.last_error = None
        
        # ARQUIVAR USUÁRIOS DO TOKEN ANTIGO
        archived_count = BotUser.query.filter_by(bot_id=bot_id, archived=False).count()
        if archived_count > 0:
            BotUser.query.filter_by(bot_id=bot_id, archived=False).update({
                'archived': True,
                'archived_reason': 'token_changed',
                'archived_at': get_brazil_time()
            })
        
        bot.total_users = 0
        db.session.commit()

        # ✅ SEMPRE INICIAR BOT APÓS TROCA DE TOKEN
        try:
            # force_webhook=True: garante que o webhook do Telegram é recadastrado
            # com o NOVO token mesmo que um auto-start concorrente já tenha
            # re-registrado o bot no Redis (evita race que deixava o webhook
            # vazio/antigo — bug que impedia o bot de receber mensagens).
            bot_manager.start_bot(
                bot_id=bot_id,
                token=new_token,
                config=bot.config.to_dict() if bot.config else {},
                force_webhook=True
            )
            bot.is_running = True
            bot.manually_disabled = False
            bot.last_started = get_brazil_time()
            bot.last_error = None
            db.session.commit()
            logger.info(f"Bot {bot_id} iniciado e marcado como ONLINE após atualização de token")
        except Exception as e:
            bot.last_error = str(e)
            db.session.commit()
            logger.error(f"Erro ao iniciar bot {bot_id} após troca de token: {e}")

        return jsonify({
            'message': f'Token atualizado! {archived_count} usuários arquivados.',
            'bot': bot.to_dict(),
            'changes': {
                'old_username': bot.username,
                'new_username': bot_info.get('username'),
                'users_archived': archived_count,
                'was_auto_stopped': was_running
            }
        }), 200
        
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao atualizar token do bot {bot_id}: {e}")
        return jsonify({'error': 'Erro ao atualizar token'}), 400


# ==================== POOL BOTS API (Endpoint alternativo) ====================

@dashboard_bp.route('/api/pool-bots/<int:pool_bot_id>', methods=['DELETE'])
@login_required
@csrf.exempt
def api_delete_pool_bot(pool_bot_id):
    """
    Remove bot do pool usando o ID da associação PoolBot
    Endpoint alternativo para /api/redirect-pools/<id>/bots/<id>
    """
    from internal_logic.core.models import PoolBot, RedirectPool
    
    pool_bot = PoolBot.query.join(RedirectPool).filter(
        PoolBot.id == pool_bot_id,
        RedirectPool.user_id == current_user.id
    ).first_or_404()
    
    try:
        db.session.delete(pool_bot)
        db.session.commit()
        
        return jsonify({
            'success': True,
            'message': 'Bot removido do pool!'
        })
        
    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao remover bot do pool {pool_bot_id}: {e}")
        return jsonify({'error': 'Erro ao remover bot do pool'}), 500


@dashboard_bp.route('/monitoring')
@login_required
def monitoring_page():
    """Painel de monitoria do pipeline Meta CAPI.

    Suporta ?format=json para auto-refresh via Alpine.js.
    """
    from internal_logic.core.redis_manager import get_redis_connection
    from rq import Queue

    r = get_redis_connection()

    now = time.time()
    capi_heartbeat = r.get('gb:heartbeat:capi_sender')
    reconcile_heartbeat = r.get('gb:heartbeat:reconcile')
    last_error = r.get('gb:last_capi_error')
    if isinstance(last_error, bytes):
        last_error = last_error.decode('utf-8')

    capi_seconds_ago = int(now - float(capi_heartbeat)) if capi_heartbeat else None
    reconcile_seconds_ago = int(now - float(reconcile_heartbeat)) if reconcile_heartbeat else None

    rq_conn = get_redis_connection(decode_responses=False)
    queues = {}
    for qname in ('tasks', 'tracking', 'marathon', 'gateway', 'webhook'):
        q = Queue(qname, connection=rq_conn)
        queues[qname] = q.count

    from internal_logic.core.models import Payment
    one_hour_ago = datetime.utcnow() - timedelta(hours=1)
    paid_last_hour = Payment.query.filter(
        Payment.status == 'paid',
        Payment.paid_at >= one_hour_ago,
    ).count()
    with_purchase = Payment.query.filter(
        Payment.status == 'paid',
        Payment.paid_at >= one_hour_ago,
        Payment.meta_purchase_sent == True,
    ).count()

    fmt = request.args.get('format')
    if fmt == 'json':
        return jsonify({
            'capi_alive': capi_heartbeat is not None,
            'capi_seconds_ago': capi_seconds_ago,
            'reconcile_alive': reconcile_heartbeat is not None,
            'reconcile_seconds_ago': reconcile_seconds_ago,
            'last_error': last_error,
            'queues': queues,
            'paid_last_hour': paid_last_hour,
            'with_purchase': with_purchase,
            'pct_purchase': round(with_purchase / paid_last_hour * 100, 1) if paid_last_hour > 0 else None,
        })

    return render_template('monitoring.html',
        capi_alive=capi_heartbeat is not None,
        capi_seconds_ago=capi_seconds_ago,
        reconcile_alive=reconcile_heartbeat is not None,
        reconcile_seconds_ago=reconcile_seconds_ago,
        last_error=last_error,
        queues=queues,
        paid_last_hour=paid_last_hour,
        with_purchase=with_purchase,
        pct_purchase=round(with_purchase / paid_last_hour * 100, 1) if paid_last_hour > 0 else None,
    )

