import logging
import requests
from typing import Dict, Optional, Any
from .gateway_interface import PaymentGateway

logger = logging.getLogger(__name__)

TICHUPAY_API = "https://tichupay.com"


class TichuPayGateway(PaymentGateway):
    """
    Gateway TichuPay - PIX normal (cobranca avulsa).

    API: https://tichupay.com
    Auth: header x-api-key
    Valores: REAIS (ex: 50.00)
    """

    def __init__(self, api_key: str):
        self.api_key = (api_key or "").strip()
        self.base_url = TICHUPAY_API
        self.headers = {
            "x-api-key": self.api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        logger.info("TichuPay Gateway inicializado")

    def _request(self, method: str, path: str, json_data: dict = None) -> Optional[dict]:
        url = f"{self.base_url}{path}"
        try:
            resp = requests.request(
                method=method,
                url=url,
                headers=self.headers,
                json=json_data,
                timeout=30,
            )
            logger.debug(f"TichuPay {method} {path} -> {resp.status_code}")
            if resp.status_code in (200, 201):
                try:
                    return resp.json()
                except Exception:
                    logger.warning(f"TichuPay {method} {path}: resposta nao-JSON")
                    return None
            logger.warning(
                f"TichuPay {method} {path} -> {resp.status_code}: {(resp.text or '')[:300]}"
            )
            return None
        except requests.exceptions.Timeout:
            logger.error(f"TichuPay timeout {method} {path}")
            return None
        except requests.exceptions.ConnectionError as e:
            logger.error(f"TichuPay connection error {method} {path}: {e}")
            return None
        except Exception as e:
            logger.error(f"TichuPay error {method} {path}: {e}")
            return None

    def generate_pix(
        self,
        amount: float,
        description: str,
        payment_id: str,
        customer_data: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        try:
            if not self.validate_amount(amount):
                return {
                    "transaction_id": None,
                    "pix_code": None,
                    "qr_code_url": None,
                    "payment_id": payment_id,
                    "qr_code_base64": None,
                    "expires_at": None,
                    "status": "error",
                    "error": "Valor invalido",
                }

            # TichuPay espera valor em REAIS (2 casas). Ex: 50.00
            amount_brl = round(float(amount) + 1e-9, 2)
            cdata = customer_data or {}

            payload = {
                "amount": amount_brl,
                "description": (description or "Pagamento Grimbots")[:140],
                "external_id": str(payment_id)[:255],
                "webhook_url": self.get_webhook_url(),
            }

            # Campos opcionais do cliente (so envia se houver dado real)
            name = (cdata.get("name") or "").strip()
            document = (cdata.get("cpf") or cdata.get("document") or "").strip()
            email = (cdata.get("email") or "").strip()
            if name or document:
                customer = {}
                if name:
                    customer["name"] = name[:120]
                if document:
                    customer["document"] = document
                # external_id do cliente ajuda reaproveitamento/idempotencia do lado TichuPay
                customer["id"] = str(payment_id)[:128]
                payload["customer"] = customer
            if email:
                # TichuPay nao documenta email no customer; ignorar para nao enviar campo invalido
                pass

            logger.info(
                f"TichuPay: Gerando PIX - Amount: R${amount_brl:.2f}, PaymentID: {payment_id}"
            )

            data = self._request("POST", "/api/pix/create", json_data=payload)
            if not data or not data.get("success"):
                err = None
                if isinstance(data, dict):
                    err = data.get("error") or data.get("code") or data.get("message")
                return {
                    "transaction_id": None,
                    "pix_code": None,
                    "qr_code_url": None,
                    "payment_id": payment_id,
                    "qr_code_base64": None,
                    "expires_at": None,
                    "status": "error",
                    "error": err or "Falha na comunicacao com o gateway",
                }

            tx = data.get("transaction") or data
            pix_code = tx.get("pix_copia_cola") or tx.get("pix_code") or ""
            txid = tx.get("txid") or tx.get("id") or tx.get("transaction_id") or ""
            qr_base64 = tx.get("qr_code_base64") or tx.get("qr_code")
            expires_at = tx.get("expires_at")

            if not pix_code:
                logger.warning("TichuPay: resposta sem pix_copia_cola")
                return {
                    "transaction_id": str(txid) if txid else None,
                    "pix_code": None,
                    "qr_code_url": None,
                    "payment_id": payment_id,
                    "qr_code_base64": qr_base64,
                    "expires_at": expires_at,
                    "status": "error",
                    "error": "pix_copia_cola nao retornado pela API",
                }

            qr_url = f"https://api.qrserver.com/v1/create-qr-code/?size=300x300&data={pix_code}"

            logger.info(f"TichuPay: PIX gerado - txid: {txid}")

            return {
                "transaction_id": str(txid),
                "pix_code": pix_code,
                "qr_code_url": qr_url,
                "payment_id": payment_id,
                "qr_code_base64": qr_base64,
                "expires_at": expires_at,
                "status": "pending",
                "error": None,
            }

        except Exception as e:
            logger.error(f"TichuPay generate_pix error: {e}", exc_info=True)
            return {
                "transaction_id": None,
                "pix_code": None,
                "qr_code_url": None,
                "payment_id": payment_id,
                "qr_code_base64": None,
                "expires_at": None,
                "status": "error",
                "error": str(e),
            }

    def process_webhook(self, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            payload = data or {}

            # Formato esperado: {event:"payment.confirmed", transaction_id, txid, external_id, status, ...}
            # Defensivo: aceita {event, data:{...}} ou {transaction:{...}}
            if isinstance(payload.get("data"), dict) and "event" in payload:
                charge = payload.get("data") or {}
                event = str(payload.get("event") or charge.get("status") or "")
            elif isinstance(payload.get("transaction"), dict):
                charge = payload.get("transaction") or {}
                event = str(payload.get("event") or charge.get("status") or "")
            else:
                charge = payload
                event = str(payload.get("event") or payload.get("status") or "")

            raw_status = str(charge.get("status") or event or "").lower().strip()
            status_map = {
                "paid": "paid",
                "confirmed": "paid",
                "approved": "paid",
                "completed": "paid",
                "payment.confirmed": "paid",
                "pending": "pending",
                "expired": "failed",
                "cancelled": "failed",
                "canceled": "failed",
                "failed": "failed",
            }
            status = status_map.get(raw_status, "pending" if "pending" in raw_status else "failed")

            # Se o evento disser confirmed, manda paid
            if str(event).lower().strip() in ("payment.confirmed", "confirmed"):
                status = "paid"

            payment_id = (
                charge.get("external_id")
                or charge.get("reference")
                or charge.get("payment_id")
                or ""
            )
            gateway_tx = (
                charge.get("txid")
                or charge.get("transaction_id")
                or charge.get("id")
                or ""
            )

            amount_raw = charge.get("amount")
            amount = None
            if amount_raw is not None and amount_raw != "":
                try:
                    amount = float(amount_raw)
                except (TypeError, ValueError):
                    amount = None

            payer_name = charge.get("payer_name") or charge.get("customer_name")
            payer_document = (
                charge.get("payer_document_masked")
                or charge.get("payer_document")
                or charge.get("document")
            )
            end_to_end_id = charge.get("end_to_end_id") or charge.get("endToEndId")

            logger.info(
                f"TichuPay Webhook: payment_id={payment_id} txid={gateway_tx} event={event} status={status}"
            )

            return {
                "payment_id": str(payment_id),
                "status": status,
                "gateway_transaction_id": str(gateway_tx),
                "amount": amount,
                "payer_name": payer_name,
                "payer_document": payer_document,
                "end_to_end_id": end_to_end_id,
            }

        except Exception as e:
            logger.error(f"TichuPay Webhook error: {e}", exc_info=True)
            return None

    def get_payment_status(self, transaction_id: str) -> Optional[Dict[str, Any]]:
        if not transaction_id:
            logger.error("TichuPay: transaction_id vazio")
            return None

        data = self._request("GET", f"/api/pix/{transaction_id}")
        if not data:
            return None

        # GET /api/pix/{id} retorna campos no topo; defensivo para transaction aninhado
        tx = data.get("transaction") if isinstance(data.get("transaction"), dict) else data

        raw_status = str(tx.get("status") or "").lower().strip()
        status_map = {
            "paid": "paid",
            "confirmed": "paid",
            "approved": "paid",
            "completed": "paid",
            "pending": "pending",
            "expired": "failed",
            "cancelled": "failed",
            "canceled": "failed",
            "failed": "failed",
        }
        status = status_map.get(raw_status, "pending")

        amount_raw = tx.get("amount")
        amount = None
        if amount_raw is not None and amount_raw != "":
            try:
                amount = float(amount_raw)
            except (TypeError, ValueError):
                amount = None

        gateway_tx = tx.get("txid") or tx.get("id") or transaction_id
        return {
            "transaction_id": str(transaction_id),
            "status": status,
            "gateway_transaction_id": str(gateway_tx),
            "amount": amount,
            "payer_name": tx.get("payer_name"),
            "payer_document": tx.get("payer_document_masked") or tx.get("payer_document"),
            "end_to_end_id": tx.get("end_to_end_id"),
        }

    def verify_credentials(self) -> bool:
        if not self.api_key or len(self.api_key) < 10:
            logger.warning("TichuPay: API key invalida (muito curta)")
            return False

        # Consulta um ID inexistente: 404/400 = autenticado; 401/403 = chave invalida.
        try:
            resp = requests.get(
                f"{self.base_url}/api/pix/00000000-0000-0000-0000-000000000000",
                headers=self.headers,
                timeout=15,
            )
            if resp.status_code in (200, 400, 404):
                logger.info("TichuPay: Credenciais validas")
                return True
            if resp.status_code in (401, 403):
                logger.warning(f"TichuPay: credenciais invalidas ({resp.status_code})")
                return False
            logger.warning(f"TichuPay: verificacao inconclusiva ({resp.status_code})")
            return False
        except Exception as e:
            logger.warning(f"TichuPay: falha ao verificar credenciais: {e}")
            return False

    def get_gateway_name(self) -> str:
        return "TichuPay"

    def get_gateway_type(self) -> str:
        return "tichupay"

    def get_webhook_url(self) -> str:
        base = "https://app.grimbots.online"
        try:
            from flask import current_app

            base = current_app.config.get("BASE_URL", base)
        except Exception:
            pass
        return f"{base}/webhook/payment/tichupay"
