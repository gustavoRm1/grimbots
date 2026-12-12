"""
Remarketing Blueprint - Rotas de Gestão de Campanhas
================================================
Blueprint para gerenciar campanhas de remarketing com
controle de cadência e histórico detalhado.
"""

from flask import Blueprint, render_template, jsonify, request, redirect, url_for, flash, abort
from flask_login import login_required, current_user
from internal_logic.core.extensions import db, csrf
from internal_logic.core.models import (
    Bot, RemarketingCampaign, RemarketingBlacklist, RemarketingSchedule,
    BotUser, Payment, get_brazil_time
)
from internal_logic.services.remarketing_service import get_remarketing_service
from datetime import datetime, timedelta
import logging
import json
import uuid

logger = logging.getLogger(__name__)

# Criar Blueprint
remarketing_bp = Blueprint('remarketing', __name__)


# ============================================================================
# PÁGINAS PRINCIPAIS
# ============================================================================

@remarketing_bp.route('/bots/<int:bot_id>/remarketing')
@login_required
def bot_remarketing_page(bot_id):
    """Página de remarketing do bot"""
    bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
    
    # Buscar campanhas do bot
    campaigns = RemarketingCampaign.query.filter_by(bot_id=bot_id).order_by(
        RemarketingCampaign.created_at.desc()
    ).all()
    
    # Converter para dicionários
    campaigns_list = [c.to_dict() for c in campaigns]
    
    return render_template('bot_remarketing.html', bot=bot, campaigns=campaigns_list)


@remarketing_bp.route('/history')
@login_required
def remarketing_history_page():
    """Página de histórico de todas as campanhas"""
    try:
        # EXPURGO DO HISTÓRICO - Query 100% blindada para curar erro 403
        # Remove matematicamente qualquer campanha que não pertença ao usuário
        campaigns = db.session.query(RemarketingCampaign).join(Bot).filter(
            Bot.user_id == current_user.id
        ).order_by(
            RemarketingCampaign.created_at.desc()
        ).all()
        
        # ✅# EXPURGO DE HERANÇA MALDITA - Limpeza silenciosa de dados órfãos
        # Ignora campanhas com bots inválidos que causam erro 403
        history_by_bot = {}
        for campaign in campaigns:
            # BLOQUEIO DE DADOS ÓRFÃOS - Verificar se bot existe e pertence ao usuário
            bot = Bot.query.filter_by(id=campaign.bot_id, user_id=current_user.id).first()
            if not bot:
                logger.warning(f"[EXPURGO] Ignorando campanha órfã {campaign.id} - bot_id: {campaign.bot_id}")
                continue
            
            # Adicionar group_id aos dados da campanha para o template
            campaign_dict = campaign.to_dict()
            
            # PRIORIZAR GROUP_ID REAL (para campanhas multi-bot)
            # Se existir group_id, usar; senão, usar ID da campanha como fallback
            if campaign.group_id:
                campaign_dict['group_id'] = campaign.group_id
            else:
                campaign_dict['group_id'] = str(campaign.id) if campaign.id else 'N/A'
            
            # Garantir chaves obrigatórias para o template
            # RemarketingCampaign não tem updated_at, usar created_at ou completed_at
            campaign_dict['last_activity'] = campaign.completed_at or campaign.started_at or campaign.created_at
            campaign_dict['status'] = campaign.status or 'unknown'
            campaign_dict['total_sent'] = campaign.total_sent or 0
            campaign_dict['success_count'] = campaign.total_sent or 0  # success_count = total_sent para compatibilidade
            campaign_dict['bot_name'] = bot.name
            
            # LÓGICA DE MULTI-BOT: Agrupar por group_id se existir
            grouping_key = campaign.group_id or f"bot_{campaign.bot_id}"
            
            # Se ainda não existe entrada para este grupo, criar
            if grouping_key not in history_by_bot:
                history_by_bot[grouping_key] = campaign_dict
                # Inicializar set para rastrear bots únicos neste grupo
                history_by_bot[grouping_key]['bot_ids'] = set()
                history_by_bot[grouping_key]['bot_ids'].add(campaign.bot_id)
                history_by_bot[grouping_key]['bot_count'] = 1  # Inicial com 1 bot
                history_by_bot[grouping_key]['is_multi_bot'] = bool(campaign.group_id)
            else:
                # Adicionar bot_id ao set (só incrementa se for novo bot)
                if campaign.bot_id not in history_by_bot[grouping_key]['bot_ids']:
                    history_by_bot[grouping_key]['bot_ids'].add(campaign.bot_id)
                    history_by_bot[grouping_key]['bot_count'] += 1
                # Manter a campanha mais recente como representante (já está ordenado)
            
            # Log estratégico para debug em produção
            logger.info(f"[HISTORY] Campaign {campaign.id} - group_id: {campaign.group_id} - status: {campaign.status} - grouping_key: {grouping_key}")
        
        # Limpeza crítica: Remover bot_ids set() antes de enviar para template
        # Set() não é serializável pelo Jinja2/Flask e causa TypeError 500
        for group_key, group_data in history_by_bot.items():
            if 'bot_ids' in group_data:
                # REMOVER O SET() - APENAS MANTER bot_count NUMÉRICO
                del group_data['bot_ids']
        
        # Converter para lista para template (agora seguro)
        history_list = list(history_by_bot.values())
        
        return render_template('remarketing_history.html', history=history_list)
        
    except Exception as e:
        # FORÇAR EXIBIÇÃO DO ERRO - DEBUGGER RADICAL
        print(f"DEBUG_ERROR: {str(e)}")
        import traceback
        print(traceback.format_exc())
        return f"ERRO DETECTADO: {str(e)}", 500


@remarketing_bp.route('/group/<group_id>')
@login_required
def group_remarketing_analytics(group_id):
    """
    View: Dashboard Master de Analytics Global (Multi-Bot)
    Renderiza o template com o group_id para o Smart Polling
    """
    try:
        # SEGURANÇA IDOR: Verificar se o grupo pertence ao usuário antes de renderizar
        # Verificar se existe pelo menos uma campanha no grupo e se pertence ao usuário
        campaign_check = db.session.query(RemarketingCampaign, Bot).join(
            Bot, RemarketingCampaign.bot_id == Bot.id
        ).filter(
            RemarketingCampaign.group_id == group_id,
            Bot.user_id == current_user.id
        ).first()

        if not campaign_check:
            # Tentativa de acesso a grupo inexistente ou não autorizado
            logger.warning(f"[IDOR BLOCK] Tentativa de acesso a grupo {group_id} por usuário {current_user.id}")
            abort(403)

        return render_template('group_analytics.html', group_id=group_id)

    except Exception as e:
        # FORÇAR EXIBIÇÃO DO ERRO - DEBUGGER RADICAL
        print(f"DEBUG_ERROR_GROUP: {str(e)}")
        import traceback
        print(traceback.format_exc())
        return f"ERRO DETECTADO NO GROUP: {str(e)}", 500


# ============================================================================
# APIs DE GESTÃO DE CAMPANHAS
# ============================================================================

@remarketing_bp.route('/api/bots/<int:bot_id>/remarketing/campaigns', methods=['GET'])
@login_required
def get_remarketing_campaigns(bot_id):
    """Lista campanhas de remarketing de um bot"""
    try:
        bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
        
        campaigns = RemarketingCampaign.query.filter_by(bot_id=bot_id).order_by(
            RemarketingCampaign.created_at.desc()
        ).all()
        
        campaigns_data = [c.to_dict() for c in campaigns]
        
        logger.info(f"📋 Retornando {len(campaigns_data)} campanhas para bot {bot_id}")
        
        return jsonify(campaigns_data)
        
    except Exception as e:
        logger.error(f"❌ Erro ao listar campanhas do bot {bot_id}: {e}", exc_info=True)
        return jsonify({'error': f'Erro ao listar campanhas: {str(e)}'}), 500


@remarketing_bp.route('/api/bots/<int:bot_id>/remarketing/campaigns', methods=['POST'])
@login_required
@csrf.exempt
def create_remarketing_campaign(bot_id):
    """Cria nova campanha de remarketing"""
    try:
        bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first()
        if not bot:
            logger.error(f"[REMARKETING] Bot não encontrado ou sem permissão. BotID recebido: {bot_id}, UserID logado: {current_user.id}")
            return jsonify({"error": "Bot não encontrado ou você não tem permissão", "bot_id": bot_id}), 404
        
        data = request.get_json() or {}
        
        # Processar agendamento
        scheduled_at = None
        status = 'draft'
        
        if data.get('scheduled_at'):
            try:
                scheduled_at_str = data.get('scheduled_at')
                scheduled_at = datetime.fromisoformat(scheduled_at_str.replace('Z', '+00:00'))
                
                # Validar se está no futuro
                if scheduled_at <= get_brazil_time():
                    return jsonify({'error': 'A data e hora devem ser no futuro'}), 400
                
                status = 'scheduled'
                logger.info(f"📅 Campanha agendada para: {scheduled_at}")
            except Exception as e:
                logger.error(f"❌ Erro ao processar scheduled_at: {e}")
                return jsonify({'error': f'Data/hora inválida: {str(e)}'}), 400
        
        # Criar campanha
        campaign = RemarketingCampaign(
            bot_id=bot_id,
            name=data.get('name'),
            message=data.get('message'),
            media_url=data.get('media_url'),
            media_type=data.get('media_type'),
            audio_enabled=data.get('audio_enabled', False),
            audio_url=data.get('audio_url', ''),
            buttons=data.get('buttons', []),
            target_audience=data.get('target_audience', 'non_buyers'),
            days_since_last_contact=data.get('days_since_last_contact', 3),
            exclude_buyers=data.get('exclude_buyers', True),
            cooldown_hours=data.get('cooldown_hours', 24),
            scheduled_at=scheduled_at,
            status=status,
            group_id=data.get('group_id')  # Para campanhas multi-bot
        )
        
        db.session.add(campaign)
        db.session.commit()
        db.session.refresh(campaign)
        
        logger.info(f"✅ Campanha criada: {campaign.name} (ID: {campaign.id})")
        
        return jsonify(campaign.to_dict()), 201
        
    except Exception as e:
        db.session.rollback()
        logger.error(f"❌ Erro ao criar campanha para bot {bot_id}: {e}", exc_info=True)
        return jsonify({'error': f'Erro ao criar campanha: {str(e)}'}), 500


@remarketing_bp.route('/api/bots/<int:bot_id>/remarketing/campaigns/<int:campaign_id>', methods=['PUT'])
@login_required
@csrf.exempt
def update_remarketing_campaign(bot_id, campaign_id):
    """Atualiza campanha existente"""
    try:
        bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
        campaign = RemarketingCampaign.query.filter_by(id=campaign_id, bot_id=bot_id).first_or_404()
        data = request.get_json() or {}
        
        # Atualizar campos permitidos
        if 'name' in data:
            campaign.name = data['name']
        if 'message' in data:
            campaign.message = data['message']
        if 'media_url' in data:
            campaign.media_url = data['media_url']
        if 'media_type' in data:
            campaign.media_type = data['media_type']
        if 'audio_enabled' in data:
            campaign.audio_enabled = bool(data['audio_enabled'])
        if 'audio_url' in data:
            campaign.audio_url = data['audio_url']
        if 'buttons' in data:
            campaign.buttons = data['buttons']
        if 'target_audience' in data:
            campaign.target_audience = data['target_audience']
        if 'days_since_last_contact' in data:
            campaign.days_since_last_contact = int(data['days_since_last_contact'])
        if 'exclude_buyers' in data:
            campaign.exclude_buyers = bool(data['exclude_buyers'])
        if 'cooldown_hours' in data:
            campaign.cooldown_hours = int(data['cooldown_hours'])
        
        # Processar agendamento
        if 'scheduled_at' in data:
            try:
                scheduled_at_str = data.get('scheduled_at')
                if scheduled_at_str:
                    scheduled_at = datetime.fromisoformat(scheduled_at_str.replace('Z', '+00:00'))
                    
                    if scheduled_at <= get_brazil_time():
                        return jsonify({'error': 'A data e hora devem ser no futuro'}), 400
                    
                    campaign.scheduled_at = scheduled_at
                    campaign.status = 'scheduled'
                else:
                    campaign.scheduled_at = None
                    campaign.status = 'draft'
            except Exception as e:
                return jsonify({'error': f'Data/hora inválida: {str(e)}'}), 400
        
        db.session.commit()
        
        logger.info(f"✅ Campanha {campaign_id} atualizada")
        
        return jsonify(campaign.to_dict())
        
    except Exception as e:
        db.session.rollback()
        logger.error(f"❌ Erro ao atualizar campanha {campaign_id}: {e}", exc_info=True)
        return jsonify({'error': f'Erro ao atualizar campanha: {str(e)}'}), 500


@remarketing_bp.route('/api/bots/<int:bot_id>/remarketing/campaigns/<int:campaign_id>', methods=['DELETE'])
@login_required
@csrf.exempt
def delete_remarketing_campaign(bot_id, campaign_id):
    """Exclui campanha"""
    try:
        bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
        campaign = RemarketingCampaign.query.filter_by(id=campaign_id, bot_id=bot_id).first_or_404()
        
        # Verificar se está em andamento
        service = get_remarketing_service()
        status = service.get_campaign_status(campaign_id)
        if status.get('is_running'):
            return jsonify({'error': 'Não é possível excluir campanha em andamento'}), 400
        
        db.session.delete(campaign)
        db.session.commit()
        
        logger.info(f"✅ Campanha {campaign_id} excluída")
        
        return jsonify({'success': True})
        
    except Exception as e:
        db.session.rollback()
        logger.error(f"❌ Erro ao excluir campanha {campaign_id}: {e}", exc_info=True)
        return jsonify({'error': f'Erro ao excluir campanha: {str(e)}'}), 500


@remarketing_bp.route('/api/bots/<int:bot_id>/remarketing/campaigns/<int:campaign_id>/send', methods=['POST'])
@login_required
@csrf.exempt
def send_remarketing_campaign(bot_id, campaign_id):
    """Dispara campanha imediatamente"""
    try:
        bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first()
        if not bot:
            logger.error(f"[REMARKETING] Bot não encontrado ou sem permissão. BotID recebido: {bot_id}, UserID logado: {current_user.id}")
            return jsonify({"error": "Bot não encontrado ou você não tem permissão", "bot_id": bot_id}), 404

        campaign = RemarketingCampaign.query.filter_by(id=campaign_id, bot_id=bot_id).first()
        if not campaign:
            logger.error(f"[REMARKETING] Campanha não encontrada. CampID recebido: {campaign_id}, BotID: {bot_id}")
            return jsonify({"error": "Campanha não encontrada no banco", "campaign_id": campaign_id}), 404
        
        # Verificar se já está em andamento
        if campaign.status == 'sending':
            return jsonify({'error': 'Campanha já está em andamento'}), 400
        
        # Iniciar envio assíncrono
        service = get_remarketing_service()
        service.send_campaign_async(campaign_id, current_user.id)
        
        logger.info(f"🚀 Campanha {campaign_id} disparada para bot {bot_id}")
        
        return jsonify({
            'success': True,
            'message': 'Campanha iniciada com sucesso',
            'campaign_id': campaign_id
        })
        
    except Exception as e:
        logger.error(f"❌ Erro ao disparar campanha {campaign_id}: {e}", exc_info=True)
        return jsonify({'error': f'Erro ao disparar campanha: {str(e)}'}), 500


@remarketing_bp.route('/api/bots/<int:bot_id>/remarketing/campaigns/<int:campaign_id>/stop', methods=['POST'])
@login_required
@csrf.exempt
def stop_remarketing_campaign(bot_id, campaign_id):
    """Para campanha em andamento"""
    try:
        bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
        campaign = RemarketingCampaign.query.filter_by(id=campaign_id, bot_id=bot_id).first_or_404()
        
        service = get_remarketing_service()
        success = service.stop_campaign(campaign_id)
        
        if success:
            logger.info(f"⏹️ Campanha {campaign_id} parada com sucesso")
            return jsonify({'success': True, 'message': 'Campanha parada'})
        else:
            return jsonify({'error': 'Campanha não está em andamento'}), 400
        
    except Exception as e:
        logger.error(f"❌ Erro ao parar campanha {campaign_id}: {e}", exc_info=True)
        return jsonify({'error': f'Erro ao parar campanha: {str(e)}'}), 500


@remarketing_bp.route('/api/bots/<int:bot_id>/remarketing/campaigns/<int:campaign_id>/status', methods=['GET'])
@login_required
def get_campaign_status(bot_id, campaign_id):
    """Retorna status detalhado da campanha"""
    try:
        bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
        campaign = RemarketingCampaign.query.filter_by(id=campaign_id, bot_id=bot_id).first_or_404()
        
        service = get_remarketing_service()
        status_data = service.get_campaign_status(campaign_id)
        
        return jsonify(status_data)
        
    except Exception as e:
        logger.error(f"❌ Erro ao obter status da campanha {campaign_id}: {e}", exc_info=True)
        return jsonify({'error': f'Erro ao obter status: {str(e)}'}), 500


# ============================================================================
# APIs DE BLACKLIST
# ============================================================================

@remarketing_bp.route('/api/bots/<int:bot_id>/remarketing/blacklist', methods=['GET'])
@login_required
def get_remarketing_blacklist(bot_id):
    """Lista usuários na blacklist"""
    try:
        bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
        
        blacklist = RemarketingBlacklist.query.filter_by(bot_id=bot_id).order_by(
            RemarketingBlacklist.created_at.desc()
        ).all()
        
        blacklist_data = []
        for entry in blacklist:
            # Buscar nome do usuário
            user = BotUser.query.filter_by(
                bot_id=bot_id,
                telegram_user_id=entry.telegram_user_id
            ).first()
            
            blacklist_data.append({
                'id': entry.id,
                'telegram_user_id': entry.telegram_user_id,
                'name': user.full_name if user else 'Desconhecido',
                'reason': entry.reason,
                'created_at': entry.created_at.isoformat() if entry.created_at else None
            })
        
        return jsonify(blacklist_data)
        
    except Exception as e:
        logger.error(f"❌ Erro ao listar blacklist do bot {bot_id}: {e}", exc_info=True)
        return jsonify({'error': f'Erro ao listar blacklist: {str(e)}'}), 500


@remarketing_bp.route('/api/bots/<int:bot_id>/remarketing/blacklist/<int:entry_id>', methods=['DELETE'])
@login_required
@csrf.exempt
def remove_from_blacklist(bot_id, entry_id):
    """Remove usuário da blacklist"""
    try:
        bot = Bot.query.filter_by(id=bot_id, user_id=current_user.id).first_or_404()
        entry = RemarketingBlacklist.query.filter_by(id=entry_id, bot_id=bot_id).first_or_404()
        
        db.session.delete(entry)
        db.session.commit()
        
        logger.info(f"✅ Usuário {entry.telegram_user_id} removido da blacklist do bot {bot_id}")
        
        return jsonify({'success': True})
        
    except Exception as e:
        db.session.rollback()
        logger.error(f"❌ Erro ao remover da blacklist: {e}", exc_info=True)
        return jsonify({'error': f'Erro ao remover da blacklist: {str(e)}'}), 500


# ============================================================================
# REMARKETING MULTI-BOT (GERAL)
# ============================================================================

@remarketing_bp.route('/api/group/<group_id>/stats', methods=['GET'])
@login_required
def get_group_stats(group_id):
    """Retorna estatísticas consolidadas do grupo para polling em tempo real"""
    try:
        # SEGURANÇA IDOR: Verificar se grupo pertence ao usuário
        campaign_check = db.session.query(RemarketingCampaign, Bot).join(
            Bot, RemarketingCampaign.bot_id == Bot.id
        ).filter(
            RemarketingCampaign.group_id == group_id,
            Bot.user_id == current_user.id
        ).first()

        if not campaign_check:
            logger.warning(f"[IDOR BLOCK] Tentativa de acesso a stats do grupo {group_id} por usuário {current_user.id}")
            return jsonify({'error': 'Grupo não encontrado ou sem permissão'}), 404

        # Buscar todas as campanhas do grupo
        campaigns = db.session.query(RemarketingCampaign).join(Bot).filter(
            RemarketingCampaign.group_id == group_id,
            Bot.user_id == current_user.id
        ).all()

        # Consolidar estatísticas
        total_sent = sum(c.total_sent or 0 for c in campaigns)
        total_failed = sum(c.total_failed or 0 for c in campaigns)
        total_targets = sum(c.total_targets or 0 for c in campaigns)
        
        # Status consolidado
        completed_campaigns = sum(1 for c in campaigns if c.status == 'completed')
        sending_campaigns = sum(1 for c in campaigns if c.status == 'sending')
        queued_campaigns = sum(1 for c in campaigns if c.status == 'queued')
        failed_campaigns = sum(1 for c in campaigns if c.status == 'failed')

        stats = {
            'group_id': group_id,
            'total_campaigns': len(campaigns),
            'completed_campaigns': completed_campaigns,
            'sending_campaigns': sending_campaigns,
            'queued_campaigns': queued_campaigns,
            'failed_campaigns': failed_campaigns,
            'total_sent': total_sent,
            'total_failed': total_failed,
            'total_targets': total_targets,
            'total_blocked': 0,  # Campo adicional para compatibilidade
            'success_rate': round((total_sent / total_targets * 100), 1) if total_targets > 0 else 0,
            'progress_percent': round(((total_sent + total_failed) / total_targets * 100), 1) if total_targets > 0 else 0,
            'last_updated': max((c.completed_at or c.started_at or c.created_at) for c in campaigns).isoformat() if campaigns and len(campaigns) > 0 else None
        }

        # Estrutura alinhada com expectativa do frontend - campaigns individuais
        campaign_details = []
        for campaign in campaigns:
            campaign_details.append({
                'id': campaign.id,
                'name': campaign.name,
                'bot_id': campaign.bot_id,
                'bot_name': campaign.bot.name if campaign.bot else 'Bot Desconhecido',
                'status': campaign.status,
                'total_targets': campaign.total_targets or 0,
                'total_sent': campaign.total_sent or 0,
                'total_failed': campaign.total_failed or 0,
                'progress_percent': round(((campaign.total_sent or 0) + (campaign.total_failed or 0)) / (campaign.total_targets or 1) * 100, 1) if campaign.total_targets else 0,
                'created_at': campaign.created_at.isoformat() if campaign.created_at else None,
                'started_at': campaign.started_at.isoformat() if campaign.started_at else None,
                'completed_at': campaign.completed_at.isoformat() if campaign.completed_at else None
            })

        response_data = {
            'global_stats': stats,
            'campaigns': campaign_details  # Campanhas individuais para "Corrida Individual"
        }

        logger.info(f"[GROUP_STATS] Stats do grupo {group_id} para usuário {current_user.id}: {stats}")
        return jsonify(response_data)

    except Exception as e:
        logger.error(f"Erro ao obter stats do grupo {group_id}: {e}", exc_info=True)
        return jsonify({'error': f'Erro ao obter estatísticas: {str(e)}'}), 500


@remarketing_bp.route('/api/general', methods=['POST'])
@login_required
@csrf.exempt
def create_general_remarketing():
    try:
        data = request.get_json() or {}
        bot_ids = data.get('bot_ids', [])
        if not bot_ids: 
            return jsonify({'error': 'Nenhum bot selecionado'}), 400

        # Processar agendamento (ref: endpoint per-bot linha 200-217)
        scheduled_at = None
        status = 'queued'
        if data.get('scheduled_at'):
            try:
                scheduled_at_str = data.get('scheduled_at')
                scheduled_at = datetime.fromisoformat(scheduled_at_str.replace('Z', '+00:00'))
                if scheduled_at <= get_brazil_time():
                    return jsonify({'error': 'A data e hora devem ser no futuro'}), 400
                status = 'scheduled'
                logger.info(f"📅 Campanha geral agendada para: {scheduled_at}")
            except Exception as e:
                logger.error(f"❌ Erro ao processar scheduled_at: {e}")
                return jsonify({'error': f'Data/hora inválida: {str(e)}'}), 400

        group_id = str(uuid.uuid4())
        campaign_data = {
            'name': data.get('name', 'Campanha Geral'),
            'message': data.get('message'),
            'buttons': data.get('buttons', []),
            'target_audience': data.get('audience_segment', 'all_users'),
            'days_since_last_contact': data.get('days_since_last_contact', 0),
            'exclude_buyers': data.get('exclude_buyers', True),
            'cooldown_hours': data.get('cooldown_hours', 24),
            'status': status,
            'scheduled_at': scheduled_at,
            'group_id': group_id,
            'media_url': data.get('media_url'),
            'media_type': data.get('media_type', 'video'),
            'audio_enabled': data.get('audio_enabled', False),
            'audio_url': data.get('audio_url')
        }

        valid_bot_ids = [b.id for b in Bot.query.filter_by(user_id=current_user.id).all()]
        safe_bot_ids = [int(bid) for bid in bot_ids if int(bid) in valid_bot_ids]
        created_campaigns = []

        from bot_manager import BotManager
        local_bot_manager = BotManager(socketio=None, scheduler=None, user_id=current_user.id)

        for bot_id in safe_bot_ids:
            # Evitar colisão de group_id no construtor
            current_campaign_data = campaign_data.copy()
            campaign = RemarketingCampaign(bot_id=bot_id, **current_campaign_data)
            db.session.add(campaign)
            db.session.flush() # Gera ID

            # Cálculo de targets real na origem
            total_targets = local_bot_manager.count_eligible_leads(
                bot_id=bot_id,
                target_audience=current_campaign_data['target_audience']
            )
            campaign.total_targets = total_targets
            db.session.flush()

            created_campaigns.append({'bot_id': bot_id, 'campaign_id': campaign.id})

        db.session.commit()

        # Disparo Assíncrono — só enviar se imediato (campanhas agendadas são disparadas pelo cron)
        if status != 'scheduled':
            service = get_remarketing_service()
            for c in created_campaigns:
                service.send_campaign_async(c['campaign_id'], current_user.id)

        return jsonify({'success': True, 'group_id': group_id, 'campaigns': created_campaigns, 'scheduled': status == 'scheduled'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

# ============================================================================
# SERIES DE REMARKETING RECORRENTE ("TODOS OS DIAS")
# ============================================================================

DIAS_LABEL = ['Seg', 'Ter', 'Qua', 'Qui', 'Sex', 'Sab', 'Dom']


def _validar_hora(valor):
    """Aceita apenas 'HH:MM' entre 00:00 e 23:59."""
    if not isinstance(valor, str):
        return None
    partes = valor.strip().split(':')
    if len(partes) != 2:
        return None
    try:
        hh, mm = int(partes[0]), int(partes[1])
    except (TypeError, ValueError):
        return None
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return '%02d:%02d' % (hh, mm)


def _validar_dias(valor):
    """Lista de inteiros 0..6 (0=segunda). Vazio/invalido -> todos os dias."""
    if not isinstance(valor, (list, tuple)) or not valor:
        return [0, 1, 2, 3, 4, 5, 6]
    dias = []
    for item in valor:
        try:
            d = int(item)
        except (TypeError, ValueError):
            continue
        if 0 <= d <= 6 and d not in dias:
            dias.append(d)
    return sorted(dias) or [0, 1, 2, 3, 4, 5, 6]


def _stats_ultima_campanha(schedules):
    """Enviados/vendas/receita da ultima execucao de cada serie."""
    ids = [s.last_campaign_id for s in schedules if s.last_campaign_id]
    if not ids:
        return {}
    return {
        c.id: c
        for c in RemarketingCampaign.query.filter(RemarketingCampaign.id.in_(ids)).all()
    }


@remarketing_bp.route('/scheduled')
@login_required
def remarketing_scheduled_page():
    """Pagina das series recorrentes: o que vai disparar e quando."""
    from internal_logic.services.remarketing_scheduler import estimate_audience

    now = get_brazil_time()
    bots = {b.id: b for b in Bot.query.filter_by(user_id=current_user.id).all()}

    series = (
        RemarketingSchedule.query
        .filter(
            RemarketingSchedule.user_id == current_user.id,
            RemarketingSchedule.status != 'archived',
        )
        .order_by(RemarketingSchedule.next_run_at.asc())
        .all()
    )

    stats = _stats_ultima_campanha(series)

    itens = []
    grupos = {'hoje': [], 'amanha': [], 'semana': [], 'depois': [], 'pausadas': []}
    execucoes_hoje = 0
    execucoes_amanha = 0
    ativas = 0

    for serie in series:
        item = {
            'serie': serie,
            'bot': bots.get(serie.bot_id),
            'estimativa': estimate_audience(serie.bot_id, serie.payload),
            'ultima': stats.get(serie.last_campaign_id),
        }
        itens.append(item)
        if serie.status == 'active':
            ativas += 1

        if serie.status != 'active' or not serie.next_run_at:
            grupos['pausadas'].append(item)
            continue

        delta = (serie.next_run_at.date() - now.date()).days
        if delta <= 0:
            grupos['hoje'].append(item)
            execucoes_hoje += 1
        elif delta == 1:
            grupos['amanha'].append(item)
            execucoes_amanha += 1
        elif delta <= 7:
            grupos['semana'].append(item)
        else:
            grupos['depois'].append(item)

    # Resultado real das series nos ultimos 7 dias
    janela = now - timedelta(days=7)
    recentes = RemarketingCampaign.query.filter(
        RemarketingCampaign.schedule_id.isnot(None),
        RemarketingCampaign.created_at >= janela,
    ).all()
    vendas_7d = sum((c.total_sales or 0) for c in recentes)
    receita_7d = sum((c.revenue_generated or 0) for c in recentes)
    envios_7d = sum((c.total_sent or 0) for c in recentes)

    # JSON para o modal de edicao (payload incluso, sem request extra)
    series_json = [
        _serie_para_json(
            item['serie'],
            bot=item['bot'],
            estimativa=item['estimativa'],
            ultima=item['ultima'],
            com_proximas=True,
        )
        for item in itens
    ]
    bots_json = [
        {'id': b.id, 'name': b.name or ('Bot %s' % b.id), 'is_active': bool(b.is_active)}
        for b in sorted(bots.values(), key=lambda x: (not x.is_active, (x.name or '').lower()))
    ]

    return render_template(
        'remarketing_scheduled.html',
        series_json=series_json,
        bots_json=bots_json,
        grupos=grupos,
        total_series=len(series),
        series_ativas=ativas,
        execucoes_hoje=execucoes_hoje,
        execucoes_amanha=execucoes_amanha,
        envios_7d=envios_7d,
        vendas_7d=vendas_7d,
        receita_7d=receita_7d,
        dias_label=DIAS_LABEL,
        agora=now,
    )


def _serie_para_json(serie, bot=None, estimativa=None, ultima=None, com_proximas=False):
    from internal_logic.services.remarketing_scheduler import upcoming_runs

    dados = serie.to_dict(estimate=estimativa)
    dados['bot_name'] = getattr(bot, 'name', None) if bot else None
    dados['payload'] = serie.payload or {}
    if ultima is not None:
        dados['last_campaign'] = {
            'id': ultima.id,
            'status': ultima.status,
            'total_sent': ultima.total_sent or 0,
            'total_clicks': ultima.total_clicks or 0,
            'total_sales': ultima.total_sales or 0,
            'revenue_generated': float(ultima.revenue_generated or 0),
            'created_at': ultima.created_at.isoformat() if ultima.created_at else None,
        }
    else:
        dados['last_campaign'] = None
    if com_proximas:
        dados['upcoming'] = [d.isoformat() for d in upcoming_runs(serie, days=14)]
    return dados


@remarketing_bp.route('/api/scheduled', methods=['GET'])
@login_required
@csrf.exempt
def api_list_scheduled():
    """Lista as series do usuario com estimativa de publico e ultima execucao."""
    from internal_logic.services.remarketing_scheduler import estimate_audience

    try:
        series = (
            RemarketingSchedule.query
            .filter(
                RemarketingSchedule.user_id == current_user.id,
                RemarketingSchedule.status != 'archived',
            )
            .order_by(RemarketingSchedule.next_run_at.asc())
            .all()
        )
        bots = {b.id: b for b in Bot.query.filter_by(user_id=current_user.id).all()}
        stats = _stats_ultima_campanha(series)
        return jsonify([
            _serie_para_json(
                serie,
                bot=bots.get(serie.bot_id),
                estimativa=estimate_audience(serie.bot_id, serie.payload),
                ultima=stats.get(serie.last_campaign_id),
                com_proximas=True,
            )
            for serie in series
        ])
    except Exception as e:
        logger.error(f"Erro ao listar series de remarketing: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500


@remarketing_bp.route('/api/scheduled', methods=['POST'])
@login_required
@csrf.exempt
def api_create_scheduled():
    """Cria uma serie recorrente. Aceita bot_ids[] para multi-bot (mesmo group_id)."""
    from internal_logic.services.remarketing_scheduler import normalize_payload

    try:
        data = request.get_json() or {}

        bot_ids = data.get('bot_ids') or []
        if not bot_ids and data.get('bot_id'):
            bot_ids = [data.get('bot_id')]
        bot_ids = [int(b) for b in bot_ids if str(b).isdigit() or isinstance(b, int)]
        if not bot_ids:
            return jsonify({'error': 'Nenhum bot selecionado'}), 400

        bots = Bot.query.filter(Bot.id.in_(bot_ids), Bot.user_id == current_user.id).all()
        if len(bots) != len(set(bot_ids)):
            return jsonify({'error': 'Bot nao encontrado ou sem permissao'}), 404

        hora = _validar_hora(data.get('time_local') or data.get('time'))
        if not hora:
            return jsonify({'error': 'Hora invalida. Use o formato HH:MM'}), 400

        dias = _validar_dias(data.get('weekdays'))
        payload = normalize_payload(data)
        if not payload.get('message'):
            return jsonify({'error': 'Digite uma mensagem para o remarketing'}), 400

        if not data.get('name'):
            data['name'] = 'Remarketing diario %s' % hora

        group_id = data.get('group_id') or str(uuid.uuid4())
        now = get_brazil_time()

        criadas = []
        for bot in bots:
            serie = RemarketingSchedule(
                user_id=current_user.id,
                bot_id=bot.id,
                group_id=group_id,
                name=(data.get('name') or 'Remarketing diario')[:200],
                payload=payload,
                time_local=hora,
                weekdays=dias,
                status='active',
            )
            serie.next_run_at = serie.next_run_from(now)
            db.session.add(serie)
            criadas.append(serie)

        db.session.commit()

        logger.info(
            "Series de remarketing criadas: %s (user_id=%s, hora=%s, dias=%s)",
            [c.id for c in criadas], current_user.id, hora, dias,
        )

        return jsonify({
            'success': True,
            'group_id': group_id,
            'schedules': [_serie_para_json(c, com_proximas=True) for c in criadas],
        }), 201

    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao criar serie de remarketing: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500


@remarketing_bp.route('/api/scheduled/<int:schedule_id>', methods=['PUT'])
@login_required
@csrf.exempt
def api_update_scheduled(schedule_id):
    """Edita nome, hora, dias e o conteudo da serie."""
    from internal_logic.services.remarketing_scheduler import normalize_payload

    try:
        serie = RemarketingSchedule.query.filter_by(
            id=schedule_id, user_id=current_user.id
        ).first()
        if not serie:
            return jsonify({'error': 'Serie nao encontrada'}), 404

        data = request.get_json() or {}
        mudou_horario = False

        if 'time_local' in data or 'time' in data:
            hora = _validar_hora(data.get('time_local') or data.get('time'))
            if not hora:
                return jsonify({'error': 'Hora invalida. Use o formato HH:MM'}), 400
            mudou_horario = mudou_horario or (hora != serie.time_local)
            serie.time_local = hora

        if 'weekdays' in data:
            dias = _validar_dias(data.get('weekdays'))
            mudou_horario = mudou_horario or (dias != serie.days_list())
            serie.weekdays = dias

        if data.get('name'):
            serie.name = data['name'][:200]

        if any(campo in data for campo in (
            'message', 'media_url', 'media_type', 'audio_enabled', 'audio_url',
            'buttons', 'target_audience', 'days_since_last_contact',
            'exclude_buyers', 'cooldown_hours',
        )):
            serie.payload = normalize_payload({**(serie.payload or {}), **data})

        if mudou_horario:
            serie.next_run_at = serie.next_run_from(get_brazil_time())

        db.session.commit()
        return jsonify({'success': True, 'schedule': _serie_para_json(serie, com_proximas=True)})

    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao editar serie {schedule_id}: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500


@remarketing_bp.route('/api/scheduled/<int:schedule_id>/duplicate', methods=['POST'])
@login_required
@csrf.exempt
def api_duplicate_scheduled(schedule_id):
    """Duplica a serie para outros bots (mesma hora, dias, conteudo e publico)."""
    from internal_logic.services.remarketing_scheduler import normalize_payload

    try:
        serie = RemarketingSchedule.query.filter_by(
            id=schedule_id, user_id=current_user.id
        ).first()
        if not serie:
            return jsonify({'error': 'Serie nao encontrada'}), 404

        data = request.get_json() or {}
        bot_ids = data.get('bot_ids') or []
        if not bot_ids and data.get('bot_id'):
            bot_ids = [data.get('bot_id')]
        bot_ids = [int(b) for b in bot_ids if str(b).isdigit() or isinstance(b, int)]
        if not bot_ids:
            return jsonify({'error': 'Escolha pelo menos um bot'}), 400

        bots = Bot.query.filter(Bot.id.in_(bot_ids), Bot.user_id == current_user.id).all()
        if len(bots) != len(set(bot_ids)):
            return jsonify({'error': 'Bot nao encontrado ou sem permissao'}), 404

        nome = (data.get('name') or ('%s (copia)' % (serie.name or 'Remarketing')))[:200]
        payload = normalize_payload(serie.payload)
        group_id = str(uuid.uuid4())
        now = get_brazil_time()

        criadas = []
        for bot in bots:
            nova = RemarketingSchedule(
                user_id=current_user.id,
                bot_id=bot.id,
                group_id=group_id,
                name=nome,
                payload=dict(payload),
                time_local=serie.time_local,
                weekdays=serie.days_list(),
                status='active',
            )
            nova.next_run_at = nova.next_run_from(now)
            db.session.add(nova)
            criadas.append(nova)

        db.session.commit()

        logger.info(
            "Serie %s duplicada para os bots %s -> series %s",
            serie.id, [b.id for b in bots], [c.id for c in criadas],
        )

        return jsonify({
            'success': True,
            'group_id': group_id,
            'schedules': [_serie_para_json(c, com_proximas=True) for c in criadas],
        }), 201

    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao duplicar serie {schedule_id}: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500


@remarketing_bp.route('/api/scheduled/<int:schedule_id>/pause', methods=['POST'])
@login_required
@csrf.exempt
def api_pause_scheduled(schedule_id):
    try:
        serie = RemarketingSchedule.query.filter_by(
            id=schedule_id, user_id=current_user.id
        ).first()
        if not serie:
            return jsonify({'error': 'Serie nao encontrada'}), 404

        serie.status = 'paused'
        db.session.commit()
        logger.info("Serie de remarketing %s pausada", serie.id)
        return jsonify({'success': True, 'status': serie.status})

    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao pausar serie {schedule_id}: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500


@remarketing_bp.route('/api/scheduled/<int:schedule_id>/resume', methods=['POST'])
@login_required
@csrf.exempt
def api_resume_scheduled(schedule_id):
    try:
        serie = RemarketingSchedule.query.filter_by(
            id=schedule_id, user_id=current_user.id
        ).first()
        if not serie:
            return jsonify({'error': 'Serie nao encontrada'}), 404

        serie.status = 'active'
        serie.next_run_at = serie.next_run_from(get_brazil_time())
        db.session.commit()
        logger.info("Serie de remarketing %s retomada (proxima=%s)", serie.id, serie.next_run_at)
        return jsonify({
            'success': True,
            'status': serie.status,
            'next_run_at': serie.next_run_at.isoformat() if serie.next_run_at else None,
        })

    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao retomar serie {schedule_id}: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500


@remarketing_bp.route('/api/scheduled/<int:schedule_id>/run-now', methods=['POST'])
@login_required
@csrf.exempt
def api_run_scheduled_now(schedule_id):
    """Dispara a serie agora, sem mexer no horario programado."""
    from internal_logic.services.remarketing_scheduler import dispatch_schedule

    try:
        serie = RemarketingSchedule.query.filter_by(
            id=schedule_id, user_id=current_user.id
        ).first()
        if not serie:
            return jsonify({'error': 'Serie nao encontrada'}), 404
        if serie.status == 'archived':
            return jsonify({'error': 'Serie arquivada'}), 400

        campanha = dispatch_schedule(serie, advance=False)
        if campanha is None:
            return jsonify({'error': 'Bot da serie nao existe mais'}), 400

        return jsonify({
            'success': True,
            'campaign_id': campanha.id,
            'message': 'Campanha criada e enfileirada',
        })

    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao disparar serie {schedule_id}: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500


@remarketing_bp.route('/api/scheduled/<int:schedule_id>', methods=['DELETE'])
@login_required
@csrf.exempt
def api_delete_scheduled(schedule_id):
    """Arquiva a serie (nada e apagado do banco nem do historico)."""
    try:
        serie = RemarketingSchedule.query.filter_by(
            id=schedule_id, user_id=current_user.id
        ).first()
        if not serie:
            return jsonify({'error': 'Serie nao encontrada'}), 404

        serie.status = 'archived'
        db.session.commit()
        logger.info("Serie de remarketing %s arquivada", serie.id)
        return jsonify({'success': True, 'status': serie.status})

    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao arquivar serie {schedule_id}: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500
