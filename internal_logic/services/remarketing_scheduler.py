"""
Remarketing Scheduler Service
=============================
Motor das series de remarketing recorrente ("todos os dias").

Cada serie (RemarketingSchedule) gera UMA campanha por execucao. Assim os
contadores (enviados, cliques, vendas, receita) ficam isolados por dia e o
historico continua sendo a tabela remarketing_campaigns de sempre.

Chamado pelo cron de 1 minuto:
    scripts/cron_jobs.py remarketing_campaigns
      -> payment_processor.check_scheduled_remarketing_campaigns()
        -> run_due_remarketing_schedules()

Idempotencia: a linha da serie e travada (SELECT ... FOR UPDATE SKIP LOCKED) e
next_run_at e avancado no mesmo commit que cria a campanha. Duas chamadas
simultaneas nunca geram dois disparos; se a execucao falhar, next_run_at e
empurrado 10 minutos para frente em vez de perder a serie.
"""

import logging
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

PAYLOAD_CAMPOS = (
    'message',
    'media_url',
    'media_type',
    'audio_enabled',
    'audio_url',
    'buttons',
    'target_audience',
    'days_since_last_contact',
    'exclude_buyers',
    'cooldown_hours',
)


def normalize_payload(payload):
    """Normaliza o payload da serie (o que vai ser copiado para a campanha)."""
    payload = payload or {}
    limpo = {}
    for campo in PAYLOAD_CAMPOS:
        if campo in payload:
            limpo[campo] = payload.get(campo)

    limpo['message'] = (limpo.get('message') or '').strip()
    limpo['target_audience'] = limpo.get('target_audience') or 'all'
    limpo['media_type'] = limpo.get('media_type') or 'video'
    limpo['audio_enabled'] = bool(limpo.get('audio_enabled'))
    limpo['audio_url'] = limpo.get('audio_url') or ''
    limpo['exclude_buyers'] = bool(limpo.get('exclude_buyers'))
    try:
        limpo['days_since_last_contact'] = int(limpo.get('days_since_last_contact') or 0)
    except (TypeError, ValueError):
        limpo['days_since_last_contact'] = 0
    try:
        limpo['cooldown_hours'] = int(limpo.get('cooldown_hours') or 24)
    except (TypeError, ValueError):
        limpo['cooldown_hours'] = 24

    botoes = limpo.get('buttons')
    if isinstance(botoes, dict):
        botoes = [botoes]
    limpo['buttons'] = botoes if isinstance(botoes, list) else []
    return limpo


def build_campaign_from_schedule(schedule, now=None):
    """Monta (sem salvar) a RemarketingCampaign de uma execucao da serie."""
    from internal_logic.core.models import RemarketingCampaign, get_brazil_time

    now = now or get_brazil_time()
    payload = normalize_payload(schedule.payload)
    nome = '%s (%s)' % (schedule.name or 'Remarketing diario', now.strftime('%d/%m'))

    return RemarketingCampaign(
        bot_id=schedule.bot_id,
        group_id=schedule.group_id,
        schedule_id=schedule.id,
        name=nome[:200],
        message=payload.get('message') or '',
        media_url=payload.get('media_url'),
        media_type=payload.get('media_type'),
        audio_enabled=payload.get('audio_enabled', False),
        audio_url=payload.get('audio_url') or '',
        buttons=payload.get('buttons') or [],
        target_audience=payload.get('target_audience') or 'all',
        days_since_last_contact=payload.get('days_since_last_contact', 0),
        exclude_buyers=payload.get('exclude_buyers', False),
        cooldown_hours=payload.get('cooldown_hours', 24),
        status='queued',
    )


def dispatch_schedule(schedule, advance=True, now=None):
    """Cria e enfileira uma campanha para a serie.

    advance=True  -> execucao normal do cron (avanca last_run_at/runs_count/next_run_at)
    advance=False -> "enviar agora" manual (nao mexe no horario da serie)
    """
    from internal_logic.core.extensions import db
    from internal_logic.core.models import Bot, get_brazil_time
    from internal_logic.services.remarketing_service import get_remarketing_service

    now = now or get_brazil_time()

    bot = db.session.get(Bot, schedule.bot_id) if schedule.bot_id else None
    if not bot:
        schedule.status = 'paused'
        db.session.commit()
        logger.warning(
            "Serie de remarketing %s pausada: bot %s nao existe mais",
            schedule.id, schedule.bot_id,
        )
        return None

    try:
        campaign = build_campaign_from_schedule(schedule, now=now)
        db.session.add(campaign)
        db.session.flush()  # garante campaign.id antes do commit

        if advance:
            schedule.last_run_at = now
            schedule.last_campaign_id = campaign.id
            schedule.runs_count = (schedule.runs_count or 0) + 1
            schedule.next_run_at = schedule.next_run_from(now)

        db.session.commit()
    except Exception as erro:
        db.session.rollback()
        logger.error("Falha ao criar campanha da serie %s: %s", schedule.id, erro, exc_info=True)
        raise

    try:
        servico = get_remarketing_service(user_id=schedule.user_id)
        servico.send_campaign_async(campaign.id, schedule.user_id)
        logger.info(
            "Serie %s -> campanha %s enfileirada (bot_id=%s, user_id=%s, proxima=%s)",
            schedule.id, campaign.id, schedule.bot_id, schedule.user_id,
            schedule.next_run_at,
        )
    except Exception as erro:
        logger.error(
            "Falha ao enfileirar campanha %s da serie %s: %s",
            campaign.id, schedule.id, erro, exc_info=True,
        )
        try:
            campaign.status = 'failed'
            campaign.completed_at = get_brazil_time()
            db.session.commit()
        except Exception:
            db.session.rollback()

    return campaign


def run_due_remarketing_schedules(limit=20):
    """Dispara as series vencidas. Retorna quantas campanhas foram criadas."""
    from internal_logic.core.extensions import db
    from internal_logic.core.models import RemarketingSchedule, get_brazil_time

    now = get_brazil_time()

    due = (
        RemarketingSchedule.query
        .filter(
            RemarketingSchedule.status == 'active',
            RemarketingSchedule.next_run_at <= now,
        )
        .order_by(RemarketingSchedule.next_run_at.asc())
        .limit(limit)
        .with_for_update(skip_locked=True)
        .all()
    )

    if not due:
        return 0

    criadas = 0
    for schedule in due:
        try:
            if dispatch_schedule(schedule, advance=True, now=now) is not None:
                criadas += 1
        except Exception as erro:
            db.session.rollback()
            logger.error("Erro ao processar serie %s: %s", schedule.id, erro, exc_info=True)
            try:
                # Nao perde a serie: tenta de novo em 10 minutos
                alvo = db.session.get(RemarketingSchedule, schedule.id)
                if alvo is not None:
                    alvo.next_run_at = now + timedelta(minutes=10)
                    db.session.commit()
            except Exception:
                db.session.rollback()

    if criadas:
        logger.info("Series de remarketing: %s campanha(s) criada(s)", criadas)
    return criadas


def estimate_audience(bot_id, payload):
    """Estimativa de destinatarios com os mesmos filtros do sender.

    Usado apenas na tela (nao decide envio). Erro aqui nunca deve quebrar a API.
    """
    try:
        from internal_logic.core.extensions import db
        from internal_logic.core.models import (
            BotUser, Payment, RemarketingBlacklist, get_brazil_time,
        )

        dados = normalize_payload(payload)
        query = BotUser.query.filter_by(bot_id=bot_id, archived=False)

        dias = dados.get('days_since_last_contact') or 0
        if dias > 0:
            query = query.filter(
                BotUser.last_interaction <= get_brazil_time() - timedelta(days=dias)
            )

        if dados.get('exclude_buyers'):
            compradores = [
                linha[0] for linha in db.session.query(Payment.customer_user_id)
                .filter(Payment.bot_id == bot_id, Payment.status == 'paid')
                .distinct().all() if linha[0]
            ]
            if compradores:
                query = query.filter(~BotUser.telegram_user_id.in_(compradores))

        bloqueados = [
            linha[0] for linha in db.session.query(RemarketingBlacklist.telegram_user_id)
            .filter(RemarketingBlacklist.bot_id == bot_id).all() if linha[0]
        ]
        if bloqueados:
            query = query.filter(~BotUser.telegram_user_id.in_(bloqueados))

        return query.count()
    except Exception as erro:
        logger.warning("Nao foi possivel estimar publico do bot %s: %s", bot_id, erro)
        return None


def upcoming_runs(schedule, days=14):
    """Proximas execucoes da serie dentro da janela (para a tela de agendados)."""
    from internal_logic.core.models import get_brazil_time

    if schedule.status != 'active' or not schedule.next_run_at:
        return []

    limite = get_brazil_time() + timedelta(days=days)
    runs = []
    cursor = schedule.next_run_at
    guarda = 0
    while cursor and cursor <= limite and guarda < days + 1:
        runs.append(cursor)
        cursor = schedule.next_run_from(cursor)
        guarda += 1
    return runs
