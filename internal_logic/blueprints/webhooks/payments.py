"""
Webhooks Payment Blueprint - Versão Final (CTO Approved)
=======================================================
- Suporte oficial à API Paradise (Status 'approved').
- Busca Global de Emergência (Fallback por UUID).
- Validação de Credenciais para instanciamento seguro.
- Integridade Atômica com Rollback em caso de erro no banco.
- Busca robusta de pagamento com múltiplas estratégias de matching.
"""

import json
import logging
import os
from datetime import datetime
from typing import Optional
from flask import Blueprint, request, jsonify
from sqlalchemy import or_
from internal_logic.core.extensions import limiter, csrf, db
from internal_logic.core.models import Payment, Gateway, Bot, get_brazil_time, WebhookEvent
from internal_logic.services.payment_gateway import build_gateway_credentials
from gateways import GatewayFactory

logger = logging.getLogger(__name__)

webhooks_bp = Blueprint('webhooks', __name__)


def _find_payment_by_webhook(gateway_type: str, result: dict, data: dict) -> Optional[Payment]:
    """
    Busca robusta de pagamento por dados de webhook.
    Usa múltiplas estratégias de matching para garantir que o payment seja encontrado.
    Extraída da lógica do handler assíncrono (tasks_async.py) para unificação.
    """
    # Extrair identificadores do webhook
    event_id = str(result.get('gateway_transaction_id') or data.get('transaction_id') or data.get('id') or '').strip()
    event_tx = str(data.get('transaction_id') or result.get('transaction_id') or result.get('gateway_transaction_id') or '').strip()
    event_hash = str(result.get('gateway_hash') or data.get('transaction_hash') or data.get('hash') or '').strip()
    event_ref = str(
        result.get('external_reference')
        or result.get('payment_id')
        or data.get('external_id')
        or data.get('reference')
        or ''
    ).strip()
    
    # Construir query base
    payment_query = Payment.query.filter_by(gateway_type=gateway_type)
    
    # Tentativa 1: Busca por _grim_payment_id (se fornecido pelo reconciliador)
    grim_payment_id = data.get('_grim_payment_id')
    if grim_payment_id:
        try:
            payment = Payment.query.get(int(grim_payment_id))
            if payment:
                logger.info(f"🎯 Payment encontrado via _grim_payment_id: {payment.payment_id}")
                return payment
        except (ValueError, TypeError):
            pass

    # ═══════════════════════════════════════════════════════════════════════
    # Tentativa 2: FASE A — MATCH EXATO (usa índices)
    # ═══════════════════════════════════════════════════════════════════════
    # Tentamos matching EXATO primeiro porque usa índices (5-20ms).
    # Só caímos no ILIKE (full scan) se o exact match falhar.
    exact_filters = []
    seen = set()

    def _add_exact(value, column):
        if value and value not in seen:
            exact_filters.append(column == value)
            seen.add(value)

    _add_exact(event_id, Payment.gateway_transaction_id)
    _add_exact(event_id, Payment.gateway_transaction_hash)
    _add_exact(event_ref, Payment.gateway_transaction_id)
    _add_exact(event_ref, Payment.gateway_transaction_hash)
    _add_exact(event_ref, Payment.payment_id)

    if exact_filters:
        payment = payment_query.filter(or_(*exact_filters)).order_by(Payment.created_at.desc()).first()
        if payment:
            logger.info(f"🎯 Payment encontrado via exact match: {payment.payment_id}")
            return payment

    # ═══════════════════════════════════════════════════════════════════════
    # Tentativa 3: FASE B — ILIKE wildcard (fallback lento)
    # ═══════════════════════════════════════════════════════════════════════
    # ILIKE com leading wildcard NUNCA usa índice. É o último recurso.
    like_filters = []

    def _add_like(value):
        if value and value not in seen:
            like_filters.append(Payment.payment_id.ilike(f"%{value}%"))
            seen.add(value)

    if event_hash:
        like_filters.append(Payment.gateway_transaction_hash.ilike(f"%{event_hash}%"))

    if event_ref and "_" in event_ref:
        suffix = event_ref.split("_")[-1]
        like_filters.append(Payment.payment_id.ilike(f"%{suffix}%"))

    _add_like(event_id)
    _add_like(event_tx)
    _add_like(event_hash)

    if like_filters:
        payment = payment_query.filter(or_(*like_filters)).order_by(Payment.created_at.desc()).first()
        if payment:
            logger.info(f"🎯 Payment encontrado via LIKE fallback: {payment.payment_id}")
            return payment

    # ═══════════════════════════════════════════════════════════════════════
    # Tentativa 4: Busca incremental — tenta cada ID individualmente
    # ═══════════════════════════════════════════════════════════════════════
    for candidate in filter(None, [event_id, event_tx, data.get('id')]):
        payment = payment_query.filter_by(gateway_transaction_id=str(candidate).strip()).first()
        if payment:
            logger.info(f"🎯 Payment encontrado via fallback incremental: {payment.payment_id}")
            return payment

    return None


def _persist_webhook_event(gateway_type: str, result: dict, raw_payload: dict) -> None:
    """Registra evento de webhook para auditoria e deduplicação."""
    try:
        event = WebhookEvent(
            gateway_type=gateway_type,
            transaction_id=str(result.get('gateway_transaction_id') or raw_payload.get('id') or ''),
            status=str(result.get('status', '')),
            payload=raw_payload,
            received_at=get_brazil_time()
        )
        db.session.add(event)
        db.session.commit()
    except Exception as e:
        logger.warning(f"⚠️ Falha ao registrar webhook event: {e}")
        db.session.rollback()


@csrf.exempt
@webhooks_bp.route('/webhook/payment/<string:gateway_type>', methods=['POST'])
@limiter.limit("500 per minute")
def payment_webhook(gateway_type):
    """
    Rota principal do Webhook.
    Recebe o sinal, processa e garante que o banco foi atualizado antes do 200 OK.
    """
    raw_body = request.get_data(cache=True, as_text=True)
    data = request.get_json(silent=True) or {}

    # Normalização de dados caso venha como Form
    if not data and request.form:
        data = request.form.to_dict(flat=True)

    logger.info(f"🚀 Webhook {gateway_type} recebido. Processando...")

    try:
        # Chama o processador síncrono para garantir o commit
        success = _process_payment_webhook_sync(
            gateway_type,
            data,
            raw_body=raw_body,
            headers=dict(request.headers),
        )
        
        if success:
            return jsonify({'status': 'processed', 'info': 'Payment updated successfully'}), 200
        else:
            # Retorna 404 para que o Gateway saiba que o ID não foi achado no nosso banco
            return jsonify({'error': 'Payment not found or status not eligible'}), 404

    except Exception as e:
        logger.error(f"❌ Erro crítico no Webhook: {str(e)}", exc_info=True)
        return jsonify({'error': 'Internal server error'}), 500


def _verify_payment_webhook_authenticity(
    gateway_type: str,
    payment: Payment,
    event_id: str,
    raw_body: str = '',
    headers: Optional[dict] = None,
) -> bool:
    """
    Verifica autenticidade do webhook de pagamento antes de confirmar entrega:
    1. Valida assinatura caso o gateway tenha webhook_secret configurado.
    2. Confirma status 'paid' diretamente na API do gateway com as credenciais reais do usuário.
    """
    if os.environ.get('PAYMENT_WEBHOOK_TRUST_UNVERIFIED', '').lower() in {'1', 'true', 'yes'}:
        return True

    if not payment.bot:
        logger.warning(f"[SECURITY] Payment {payment.id} sem bot associado; webhook recusado")
        return False

    gt = (gateway_type or '').strip().lower()
    gateway_row = Gateway.query.filter_by(
        user_id=payment.bot.user_id,
        gateway_type=gt,
        is_active=True,
    ).first()
    if not gateway_row:
        logger.warning(
            f"[SECURITY] Gateway ativo não encontrado para user={payment.bot.user_id} gateway={gt}; webhook recusado"
        )
        return False

    credentials = build_gateway_credentials(gt, gateway_row)
    real_gateway = GatewayFactory.create_gateway(gt, credentials, use_adapter=True)
    if not real_gateway:
        logger.warning(f"[SECURITY] Falha ao instanciar gateway real {gt}; webhook recusado")
        return False

    signature_verified = False
    webhook_secret = getattr(gateway_row, 'webhook_secret', None)
    if webhook_secret and hasattr(real_gateway, 'verify_webhook'):
        try:
            sig_header = ''
            if headers:
                sig_header = (
                    headers.get('X-Webhook-Signature')
                    or headers.get('X-Signature')
                    or headers.get('X-Hub-Signature-256')
                    or ''
                )
            if not real_gateway.verify_webhook(raw_body, sig_header):
                logger.warning(f"[SECURITY] Assinatura inválida no webhook {gt} para payment {payment.id}")
                return False
            signature_verified = True
        except Exception as sig_err:
            logger.warning(f"[SECURITY] Erro ao verificar assinatura webhook {gt}: {sig_err}")
            return False

    tx_identifier = payment.gateway_transaction_id or event_id
    if gt == 'paradise':
        tx_identifier = payment.gateway_transaction_hash or payment.gateway_transaction_id or event_id

    if not tx_identifier:
        return signature_verified

    try:
        api_status = real_gateway.get_payment_status(str(tx_identifier))
    except Exception as api_err:
        logger.warning(f"[SECURITY] Falha ao consultar API {gt} para payment {payment.id}: {api_err}")
        return signature_verified

    if isinstance(api_status, dict) and api_status.get('status'):
        api_norm = str(api_status.get('status')).strip().lower()
        if api_norm in ('paid', 'approved', 'confirmed', 'completed'):
            return True
        logger.warning(
            f"[SECURITY] Webhook {gt} recusado: payload informou pago, mas API retornou status='{api_norm}' "
            f"(payment={payment.id})"
        )
        return False

    return signature_verified


def _process_payment_webhook_sync(
    gateway_type: str,
    data: dict,
    raw_body: str = '',
    headers: Optional[dict] = None,
) -> bool:
    """
    Lógica de Processamento com Integridade Garantida.
    Usa busca robusta de pagamento com múltiplas estratégias de matching.
    """
    # 1. Preparação de Credenciais Dummy (Seguindo as regras de cada gateway)
    dummy_credentials = {'api_key': 'dummy', 'product_hash': 'prod_dummy'}
    
    if gateway_type == 'paradise':
        dummy_credentials = {
            'api_key': 'sk_live_v30_dummy_1234567890abcdef1234567890abcdef',
            'product_hash': 'prod_default_v30'
        }
    elif gateway_type == 'syncpay':
        dummy_credentials = {'client_id': 'dummy', 'client_secret': 'dummy'}
    elif gateway_type == 'wiinpay':
        dummy_credentials = {'api_key': 'dummy', 'split_user_id': 'dummy'}
    elif gateway_type == 'atomopay':
        dummy_credentials = {'api_key': 'dummy', 'product_hash': 'dummy'}
    elif gateway_type == 'umbrellapag':
        dummy_credentials = {'api_key': 'dummy', 'product_hash': 'dummy'}
    elif gateway_type == 'orionpay':
        dummy_credentials = {'api_key': 'dummy'}
    elif gateway_type == 'babylon':
        dummy_credentials = {'api_key': 'dummy', 'company_id': 'dummy'}
    elif gateway_type == 'bolt':
        dummy_credentials = {'api_key': 'dummy', 'company_id': 'dummy'}
    elif gateway_type == 'aguia':
        dummy_credentials = {'api_key': 'dummy'}
    elif gateway_type == 'sigilopay':
        dummy_credentials = {'api_key': 'dummy', 'client_secret': 'dummy'}
    elif gateway_type == 'supremuspay':
        dummy_credentials = {'api_key': 'dummy'}

    elif gateway_type == 'tichupay':
        dummy_credentials = {'api_key': 'dummy'}

    # 2. Instanciamento via Factory (Adapter Pattern)
    gateway_instance = GatewayFactory.create_gateway(gateway_type, dummy_credentials, use_adapter=True)
    if not gateway_instance:
        logger.error(f"[AUDIT] Erro: Gateway {gateway_type} não suportado pela Factory.")
        return False

    # 3. Tradução do Payload (Traduz 'approved' para 'paid' e extrai IDs)
    result = gateway_instance.process_webhook(data)
    if not result:
        logger.warning(f"[AUDIT] Gateway {gateway_type} retornou None no process_webhook")
        return False

    # Extração de Identificadores
    status_recebido = str(result.get('status', '')).lower()
    event_id = str(result.get('gateway_transaction_id') or data.get('id') or '').strip()
    event_ref = str(result.get('external_reference') or data.get('reference') or '').strip()

    logger.info(f"[AUDIT] Webhook {gateway_type}: status={status_recebido} | event_id={event_id[:20] if event_id else 'N/A'}... | event_ref={event_ref[:20] if event_ref else 'N/A'}...")

    # 4. Busca Robusta de Pagamento (Múltiplas estratégias)
    payment = _find_payment_by_webhook(gateway_type, result, data)

    if not payment:
        logger.error(
            f"❌ [AUDIT] Pagamento NÃO ENCONTRADO | gateway={gateway_type} | "
            f"event_id={event_id} | event_ref={event_ref} | "
            f"result_keys={list(result.keys())} | data_keys={list(data.keys())}"
        )
        return False

    # 5. Validação e Persistência
    if payment:
        logger.info(f"[AUDIT] Payment encontrado: id={payment.id} | payment_id={payment.payment_id} | status_atual={payment.status}")
        
        # Lista de status que significam "Dinheiro no Bolso"
        if status_recebido in ['paid', 'approved', 'confirmed', 'completed']:
            # Se já estiver pago, não faz nada mas retorna sucesso (idempotência)
            if payment.status == 'paid':
                logger.info(f"[AUDIT] Pagamento {payment.id} já estava como PAID.")
                return True

            if not _verify_payment_webhook_authenticity(
                gateway_type, payment, event_id, raw_body=raw_body, headers=headers
            ):
                logger.warning(
                    f"🚫 [SECURITY] Confirmação recusada no webhook {gateway_type} para payment {payment.id}"
                )
                return False

            # 5. Processar Confirmação via Service (Centralizado)
            try:
                from internal_logic.services.payment_processor import process_payment_confirmation
                result_proc = process_payment_confirmation(payment, gateway_type)
                
                if result_proc.get('status') == 'processed':
                    logger.info(f"✅ [SUCCESS] Pagamento {payment.id} processado com sucesso!")
                    return True
                elif result_proc.get('status') == 'already_processed':
                    logger.info(f"ℹ️ [INFO] Pagamento {payment.id} já havia sido processado.")
                    return True
                else:
                    logger.warning(f"⚠️ [WARN] Processador retornou status inesperado: {result_proc}")
                    return False

            except Exception as proc_error:
                logger.error(f"❌ [ERROR] Erro ao processar confirmação de pagamento: {proc_error}", exc_info=True)
                return False

        # Status de falha/cancelamento — atualizar o payment sem entregar produto
        elif status_recebido in ['failed', 'cancelled', 'refunded', 'chargedback']:
            if payment.status not in ('paid', 'failed', 'refunded'):
                if status_recebido in ('refunded', 'chargedback'):
                    payment.status = 'refunded'
                else:
                    payment.status = 'failed'
                db.session.commit()
                logger.info(f"[AUDIT] Payment {payment.id} atualizado para {payment.status} via webhook")
            return True
    
    logger.warning(f"[AUDIT] Falha: Pagamento {event_ref or event_id} não localizado no banco.")
    return False
