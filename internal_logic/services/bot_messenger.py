"""
Bot Messenger Service
=====================
Serviço dedicado para comunicação com a API do Telegram.
Isola toda a lógica de envio de mensagens, mídia e rate limiting.
"""

import logging
import threading
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from typing import Dict, Any, Optional, List
import json
import time

logger = logging.getLogger(__name__)


class BotMessenger:
    """
    Serviço de mensageria do Telegram.
    Encapsula envio de mensagens, mídia e gestão de rate limits.
    """
    
    def __init__(self, max_concurrent: int = 10):
        """
        Inicializa o messenger com configurações de concorrência.
        
        Args:
            max_concurrent: Número máximo de requisições simultâneas
        """
        self.telegram_http_semaphore = threading.BoundedSemaphore(max_concurrent)
        self.last_send_error = None
        
        # ✅ Session reutilizável + Retry/Backoff para envios pesados
        self._telegram_session = requests.Session()
        retry = Retry(
            total=5,
            connect=5,
            read=5,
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
        
        logger.info(f"✅ BotMessenger inicializado (max_concurrent={max_concurrent})")
    
    def build_keyboard(
        self,
        buttons: List[Dict[str, Any]],
        resize_keyboard: bool = True,
        one_time_keyboard: bool = False
    ) -> Optional[Dict[str, Any]]:
        """
        Constrói um reply markup para botões inline ou teclado.
        
        Args:
            buttons: Lista de botões (dicts com 'text', 'callback_data' ou 'url')
            resize_keyboard: Se True, ajusta o tamanho do teclado
            one_time_keyboard: Se True, teclado desaparece após uso
            
        Returns:
            Dict com estrutura do reply_markup ou None
        """
        if not buttons:
            return None
        
        # Se botoes ja vieram pre-agrupados em linhas (lista de listas),
        # usar diretamente sem reagrupamento
        if buttons and isinstance(buttons[0], list):
            return {'inline_keyboard': buttons}
        
        # Verificar se é inline keyboard (tem callback_data ou url)
        is_inline = any('callback_data' in btn or 'url' in btn for btn in buttons)
        
        if is_inline:
            # Um botao por linha: lado a lado o Telegram trunca o rotulo
            # e o texto fica ilegivel no celular.
            inline_keyboard = []
            
            for btn in buttons:
                if 'url' in btn:
                    inline_keyboard.append([{'text': btn['text'], 'url': btn['url']}])
                elif 'callback_data' in btn:
                    inline_keyboard.append([{'text': btn['text'], 'callback_data': btn['callback_data']}])
            
            return {'inline_keyboard': inline_keyboard}
        else:
            # Reply keyboard tradicional
            keyboard = []
            row = []
            
            for btn in buttons:
                row.append({'text': btn['text']})
                # Máximo 2 botões por linha para reply keyboard
                if len(row) == 2:
                    keyboard.append(row)
                    row = []
            
            if row:
                keyboard.append(row)
            
            return {
                'keyboard': keyboard,
                'resize_keyboard': resize_keyboard,
                'one_time_keyboard': one_time_keyboard
            }
    
    def send_message(
        self,
        token: str,
        chat_id: str,
        message: str,
        reply_markup: Optional[Dict] = None,
        parse_mode: str = 'HTML',
        disable_notification: bool = False
    ) -> bool:
        """
        Envia mensagem de texto para o Telegram.
        
        Args:
            token: Token do bot
            chat_id: ID do chat
            message: Texto da mensagem
            reply_markup: Markup de botões opcional
            parse_mode: Modo de parsing (HTML, Markdown, etc)
            disable_notification: Se True, envia silenciosamente
            
        Returns:
            bool: True se enviado com sucesso
        """
        base_url = f"https://api.telegram.org/bot{token}"
        url = f"{base_url}/sendMessage"
        
        payload = {
            'chat_id': chat_id,
            'text': message,
            'parse_mode': parse_mode,
            'disable_notification': disable_notification
        }
        
        if reply_markup:
            payload['reply_markup'] = json.dumps(reply_markup)
        
        self.last_send_error = None
        max_attempts = 5
        attempt = 0
        last_error = None
        while attempt < max_attempts:
            attempt += 1
            try:
                with self.telegram_http_semaphore:
                    response = self._telegram_session.post(url, json=payload, timeout=10)

                result = None
                try:
                    result = response.json()
                except Exception:
                    result = None

                if response.status_code == 200 and isinstance(result, dict) and result.get('ok'):
                    logger.debug(f"✅ Mensagem enviada para chat {chat_id}")
                    self.last_send_error = None
                    return True

                error_code = None
                retry_after = None
                description = None
                if isinstance(result, dict):
                    error_code = result.get('error_code')
                    description = result.get('description')
                    params = result.get('parameters') or {}
                    if isinstance(params, dict):
                        retry_after = params.get('retry_after')

                if response.status_code == 429 or error_code == 429:
                    wait_s = 1
                    try:
                        wait_s = int(retry_after) if retry_after is not None else 1
                    except Exception:
                        wait_s = 1
                    wait_s = max(1, min(wait_s, 30))
                    self.last_send_error = {
                        'status_code': 429,
                        'error_code': 429,
                        'description': description or 'Too Many Requests',
                        'retry_after': wait_s,
                    }
                    logger.warning(
                        f"❌ HTTP 429 ao enviar mensagem para chat {chat_id}: "
                        f"retry_after={wait_s}s | attempt={attempt}/{max_attempts}"
                    )
                    time.sleep(wait_s)
                    continue

                if response.status_code in (500, 502, 503, 504):
                    backoff_s = min(2 ** (attempt - 1), 10)
                    self.last_send_error = {
                        'status_code': response.status_code,
                        'error_code': error_code,
                        'description': description,
                        'retry_after': None,
                    }
                    logger.warning(
                        f"⚠️ Telegram HTTP {response.status_code} para chat {chat_id}: "
                        f"backoff={backoff_s}s | attempt={attempt}/{max_attempts}"
                    )
                    time.sleep(backoff_s)
                    continue

                preview = ''
                try:
                    preview = response.text[:200]
                except Exception:
                    preview = ''
                self.last_send_error = {
                    'status_code': response.status_code,
                    'error_code': error_code,
                    'description': description or preview,
                    'retry_after': None,
                }
                logger.warning(f"⚠️ Erro ao enviar mensagem: {response.status_code} - {preview}")
                return False

            except Exception as e:
                last_error = e
                backoff_s = min(2 ** (attempt - 1), 10)
                self.last_send_error = {
                    'status_code': None,
                    'error_code': None,
                    'description': str(e),
                    'retry_after': None,
                }
                logger.warning(
                    f"⚠️ Exceção ao enviar mensagem (attempt={attempt}/{max_attempts}): {e} | backoff={backoff_s}s"
                )
                time.sleep(backoff_s)

        logger.error(f"❌ Falha ao enviar mensagem para chat {chat_id} após {max_attempts} tentativas: {last_error}")
        return False
    
    def send_photo(
        self,
        token: str,
        chat_id: str,
        photo_url: str,
        caption: str = '',
        reply_markup: Optional[Dict] = None,
        parse_mode: str = 'HTML'
    ) -> bool:
        """
        Envia foto via URL.
        
        Args:
            token: Token do bot
            chat_id: ID do chat
            photo_url: URL da imagem
            caption: Legenda opcional
            reply_markup: Markup de botões opcional
            parse_mode: Modo de parsing da legenda
            
        Returns:
            bool: True se enviado com sucesso
        """
        base_url = f"https://api.telegram.org/bot{token}"
        url = f"{base_url}/sendPhoto"
        
        payload = {
            'chat_id': chat_id,
            'photo': photo_url,
            'parse_mode': parse_mode
        }
        
        if caption:
            payload['caption'] = caption
        
        if reply_markup:
            payload['reply_markup'] = json.dumps(reply_markup)
        
        try:
            with self.telegram_http_semaphore:
                response = requests.post(url, json=payload, timeout=10)
            
            return response.status_code == 200 and response.json().get('ok', False)
            
        except Exception as e:
            logger.error(f"❌ Erro ao enviar foto: {e}")
            return False
    
    def send_video(
        self,
        token: str,
        chat_id: str,
        video_url: str,
        caption: str = '',
        reply_markup: Optional[Dict] = None,
        parse_mode: str = 'HTML',
        timeout: int = 30
    ) -> Optional[requests.Response]:
        """
        Envia vídeo via URL com retry e backoff.
        Usa session dedicada para uploads grandes.
        
        Args:
            token: Token do bot
            chat_id: ID do chat
            video_url: URL do vídeo
            caption: Legenda opcional
            reply_markup: Markup de botões opcional
            parse_mode: Modo de parsing
            timeout: Timeout em segundos
            
        Returns:
            Response object ou None em caso de erro
        """
        base_url = f"https://api.telegram.org/bot{token}"
        url = f"{base_url}/sendVideo"
        
        payload = {
            'chat_id': chat_id,
            'video': video_url,
            'parse_mode': parse_mode
        }
        
        if caption:
            # Telegram limita caption em 1024 chars
            if len(caption) > 1024:
                caption = caption[:1021] + '...'
            payload['caption'] = caption
        
        if reply_markup:
            payload['reply_markup'] = json.dumps(reply_markup)
        
        try:
            with self.telegram_http_semaphore:
                response = self._telegram_session.post(url, json=payload, timeout=timeout)
            
            # Validar HTTP 5xx sem quebrar fluxo
            if response is not None and response.status_code >= 500:
                try:
                    response.raise_for_status()
                except Exception as e:
                    logger.warning(f"⚠️ HTTP {response.status_code} ao enviar vídeo, mas continuando: {e}")
            
            return response
            
        except Exception as e:
            logger.error(f"❌ Erro ao enviar vídeo: {e}")
            return None
    
    def send_audio(
        self,
        token: str,
        chat_id: str,
        audio_url: str,
        caption: str = '',
        reply_markup: Optional[Dict] = None,
        parse_mode: str = 'HTML'
    ) -> bool:
        """
        Envia áudio via URL.
        
        Args:
            token: Token do bot
            chat_id: ID do chat
            audio_url: URL do áudio
            caption: Legenda opcional
            reply_markup: Markup de botões opcional
            parse_mode: Modo de parsing
            
        Returns:
            bool: True se enviado com sucesso
        """
        base_url = f"https://api.telegram.org/bot{token}"
        url = f"{base_url}/sendAudio"
        
        payload = {
            'chat_id': chat_id,
            'audio': audio_url,
            'parse_mode': parse_mode
        }
        
        if caption:
            payload['caption'] = caption
        
        if reply_markup:
            payload['reply_markup'] = json.dumps(reply_markup)
        
        try:
            with self.telegram_http_semaphore:
                response = requests.post(url, json=payload, timeout=10)
            
            return response.status_code == 200 and response.json().get('ok', False)
            
        except Exception as e:
            logger.error(f"❌ Erro ao enviar áudio: {e}")
            return False
    
    def send_document(
        self,
        token: str,
        chat_id: str,
        document_url: str,
        caption: str = '',
        reply_markup: Optional[Dict] = None,
        parse_mode: str = 'HTML'
    ) -> bool:
        """
        Envia documento via URL.
        
        Args:
            token: Token do bot
            chat_id: ID do chat
            document_url: URL do documento
            caption: Legenda opcional
            reply_markup: Markup de botões opcional
            parse_mode: Modo de parsing
            
        Returns:
            bool: True se enviado com sucesso
        """
        base_url = f"https://api.telegram.org/bot{token}"
        url = f"{base_url}/sendDocument"
        
        payload = {
            'chat_id': chat_id,
            'document': document_url,
            'parse_mode': parse_mode
        }
        
        if caption:
            payload['caption'] = caption
        
        if reply_markup:
            payload['reply_markup'] = json.dumps(reply_markup)
        
        try:
            with self.telegram_http_semaphore:
                response = requests.post(url, json=payload, timeout=10)
            
            return response.status_code == 200 and response.json().get('ok', False)
            
        except Exception as e:
            logger.error(f"❌ Erro ao enviar documento: {e}")
            return False
    
    def send_message_with_media(
        self,
        token: str,
        chat_id: str,
        message: str,
        media_type: Optional[str] = None,
        media_url: Optional[str] = None,
        audio_url: Optional[str] = None,
        reply_markup: Optional[Dict] = None
    ) -> bool:
        """
        Envia mensagem com mídia opcional (foto, vídeo, áudio).
        - t.me público: copyMessage (preserva tipo real)
        - resolve t.me p/ foto (og:image bytes) quando copyMessage falha
        - retry foto<->vídeo em mismatch
        - fallback para texto (nunca perder mensagem)
        """
        if not media_type or not media_url:
            return self.send_message(token, chat_id, message, reply_markup)

        import re as _re

        def _parse_tme(u: str):
            m = _re.match(r'^https?://(?:t\.me|telegram\.me)/([^/]+)/(\d+)/?$', (u or '').strip())
            if not m or m.group(1).lower() == 'c':
                return None
            return ('@' + m.group(1), int(m.group(2)))

        def _ok(resp):
            try:
                if resp is None:
                    return False
                if hasattr(resp, 'status_code'):
                    return resp.status_code == 200 and resp.json().get('ok', False)
                return bool(resp)
            except Exception:
                return False

        def _desc(resp):
            try:
                if resp is None:
                    return 'sem resposta'
                if hasattr(resp, 'json'):
                    j = resp.json()
                    return str(j.get('description') or getattr(resp, 'text', '') or '')
                return str(resp)
            except Exception:
                return 'erro'

        def _mismatch(resp, tried):
            d = (_desc(resp) or '').lower()
            hints = ['wrong type of the web page content', 'wrong file identifier', 'type of file mismatch',
                     'webpage_curl_failed', 'wrong remote file specified', 'failed to get http url content',
                     'there is no photo' if tried == 'photo' else 'there is no video']
            return any(h in d for h in hints)

        def _resolve_tme(u):
            t = _parse_tme(u)
            if not t:
                return None, None, None
            ch, msg = t[0].lstrip('@'), str(t[1])
            headers = {'User-Agent': 'Mozilla/5.0'}

            def _dl_photo(img_url: str):
                try:
                    ir = requests.get(img_url, timeout=15, headers=headers)
                    if ir.status_code == 200 and ir.content and len(ir.content) > 1000:
                        return ir.content
                except Exception:
                    return None
                return None

            try:
                r0 = requests.get(f"https://t.me/s/{ch}/{msg}", timeout=10, headers=headers)
                if r0.status_code == 200:
                    html = r0.text
                    block_pat = _re.compile(r'data-post="' + _re.escape(ch) + r'/' + _re.escape(msg) + r'".*?(?=class="tgme_widget_message_wrap js-widget_message_wrap|class="tgme_widget_message_centered js-widget_message_centered|$)', _re.S)
                    bm = block_pat.search(html)
                    block = bm.group(0) if bm else ''
                    has_video = ('tgme_widget_message_video_player' in block) or ('<video' in block and 'src=' in block)
                    has_photo = 'tgme_widget_message_photo_wrap' in block
                    vm = _re.search(r'<video[^>]+src="(https://[^"]+)"', block)
                    pm = _re.search(r"tgme_widget_message_photo_wrap[^>]*background-image:url\('([^']+)'", block)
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
            try:
                r1 = requests.get(f"https://t.me/{ch}/{msg}", timeout=10, headers=headers)
                if r1.status_code == 200:
                    html = r1.text
                    ov = _re.search(r'<meta property="og:video(?::url)?" content="([^"]+)"', html)
                    if ov:
                        return ov.group(1).replace('&amp;', '&'), 'video', None
                    oi = _re.search(r'<meta property="og:image" content="([^"]+)"', html)
                    if oi:
                        img_url = oi.group(1).replace('&amp;', '&')
                        return img_url, 'photo', _dl_photo(img_url)
            except Exception:
                pass
            return None, None, None

        base_url = f"https://api.telegram.org/bot{token}"
        caption_text = message[:1024] if len(message) > 1024 else message
        long_text = len(message) > 1500
        resolved_photo_bytes = None
        send_url = media_url

        tme = _parse_tme(media_url)
        if tme and media_type in ('photo', 'video'):
            try:
                payload = {'chat_id': chat_id, 'from_chat_id': tme[0], 'message_id': tme[1]}
                if not long_text and caption_text:
                    payload['caption'] = caption_text
                    payload['parse_mode'] = 'HTML'
                if reply_markup:
                    payload['reply_markup'] = json.dumps(reply_markup) if isinstance(reply_markup, dict) else reply_markup
                with self.telegram_http_semaphore:
                    r = requests.post(f"{base_url}/copyMessage", json=payload, timeout=15)
                if _ok(r):
                    if long_text:
                        return self.send_message(token, chat_id, message)
                    return True
                logger.warning(f"⚠️ copyMessage(t.me) falhou: {_desc(r)} - tentando resolver mídia")
            except Exception as e:
                logger.warning(f"⚠️ copyMessage(t.me) erro: {e} - tentando resolver mídia")
            real_url, real_kind, real_bytes = _resolve_tme(send_url)
            if real_url and real_kind == 'photo':
                media_type = 'photo'  # usa tipo real
                if real_bytes:
                    resolved_photo_bytes = real_bytes
                else:
                    send_url = real_url
            elif real_kind == 'video':
                # mantém URL t.me original para vídeo (Telegram aceita t.me; CDN mp4 pode expirar)
                media_type = 'video'

        def _send_as_resp(mtype, cap, rm):
            if mtype == 'photo':
                if resolved_photo_bytes:
                    try:
                        data = {'chat_id': str(chat_id), 'parse_mode': 'HTML'}
                        if cap:
                            data['caption'] = cap
                        if rm:
                            data['reply_markup'] = json.dumps(rm) if isinstance(rm, dict) else rm
                        with self.telegram_http_semaphore:
                            resp = requests.post(f"{base_url}/sendPhoto", data=data, files={'photo': ('photo.jpg', resolved_photo_bytes, 'image/jpeg')}, timeout=20)
                        return _ok(resp), resp
                    except Exception as e:
                        return False, None
                ok = self.send_photo(token, chat_id, send_url, cap, rm)
                return ok, ok
            if mtype == 'video':
                resp = self.send_video(token, chat_id, send_url, cap, rm)
                return _ok(resp), resp
            if mtype == 'audio':
                ok = self.send_audio(token, chat_id, send_url, cap, rm)
                return ok, ok
            return False, None

        if media_type in ('photo', 'video'):
            cap = '' if long_text else caption_text
            ok, resp = _send_as_resp(media_type, cap, reply_markup)
            if not ok and _mismatch(resp, media_type):
                alt = 'video' if media_type == 'photo' else 'photo'
                logger.warning(f"⚠️ Mismatch tipo {media_type}->{alt}, retentando...")
                # ao alternar, se era foto por bytes não faz sentido alternar
                if not (media_type == 'photo' and resolved_photo_bytes):
                    ok2, _ = _send_as_resp(alt, cap, reply_markup)
                    ok = ok2
            if ok:
                if long_text:
                    return self.send_message(token, chat_id, message)
                return True
            logger.warning("↩️ Fallback: enviando texto sem mídia (mídia falhou)")
            return self.send_message(token, chat_id, message, reply_markup)

        if media_type == 'audio':
            if long_text:
                result = self.send_audio(token, chat_id, send_url, '', reply_markup)
                if result:
                    return self.send_message(token, chat_id, message)
                return self.send_message(token, chat_id, message, reply_markup)
            ok = self.send_audio(token, chat_id, send_url, caption_text, reply_markup)
            if ok:
                return True
            return self.send_message(token, chat_id, message, reply_markup)

        logger.warning(f"⚠️ media_type desconhecido: {media_type!r} (enviando só texto)")
        return self.send_message(token, chat_id, message, reply_markup)
    
    def send_chat_action(self, token: str, chat_id: str, action: str = 'typing') -> bool:
        """Envia status "digitando..." (ou outra ação) para o chat."""
        url = f"https://api.telegram.org/bot{token}/sendChatAction"
        payload = {'chat_id': chat_id, 'action': action}
        try:
            with self.telegram_http_semaphore:
                response = requests.post(url, json=payload, timeout=5)
            return response.status_code == 200 and response.json().get('ok', False)
        except Exception as exc:
            logger.warning(f"⚠️ Erro ao enviar chat action para {chat_id}: {exc}")
            return False

    def send_reaction(self, token: str, chat_id: str, message_id, emoji: str) -> bool:
        """Reage à mensagem do lead com emoji (Telegram setMessageReaction)."""
        url = f"https://api.telegram.org/bot{token}/setMessageReaction"
        try:
            message_id = int(message_id)
        except (TypeError, ValueError):
            return False
        payload = {
            'chat_id': chat_id,
            'message_id': message_id,
            'reaction': [{'type': 'emoji', 'emoji': emoji}],
        }
        try:
            with self.telegram_http_semaphore:
                response = requests.post(url, json=payload, timeout=5)
            return response.status_code == 200 and response.json().get('ok', False)
        except Exception as exc:
            logger.warning(f"⚠️ Erro ao reagir mensagem {message_id}: {exc}")
            return False

    def answer_callback_query(
        self,
        token: str,
        callback_query_id: str,
        text: Optional[str] = None,
        show_alert: bool = False
    ) -> bool:
        """
        Responde a uma callback query (botão inline pressionado).
        
        Args:
            token: Token do bot
            callback_query_id: ID da callback query
            text: Texto opcional para mostrar
            show_alert: Se True, mostra como alerta
            
        Returns:
            bool: True se respondido com sucesso
        """
        base_url = f"https://api.telegram.org/bot{token}"
        url = f"{base_url}/answerCallbackQuery"
        
        payload = {
            'callback_query_id': callback_query_id,
            'show_alert': show_alert
        }
        
        if text:
            payload['text'] = text
        
        try:
            with self.telegram_http_semaphore:
                response = requests.post(url, json=payload, timeout=5)
            
            return response.status_code == 200 and response.json().get('ok', False)
            
        except Exception as e:
            logger.error(f"❌ Erro ao responder callback: {e}")
            return False
    
    def edit_message_text(
        self,
        token: str,
        chat_id: str,
        message_id: int,
        text: str,
        reply_markup: Optional[Dict] = None,
        parse_mode: str = 'HTML'
    ) -> bool:
        """
        Edita o texto de uma mensagem existente.
        
        Args:
            token: Token do bot
            chat_id: ID do chat
            message_id: ID da mensagem a editar
            text: Novo texto
            reply_markup: Novo markup opcional
            parse_mode: Modo de parsing
            
        Returns:
            bool: True se editado com sucesso
        """
        base_url = f"https://api.telegram.org/bot{token}"
        url = f"{base_url}/editMessageText"
        
        payload = {
            'chat_id': chat_id,
            'message_id': message_id,
            'text': text,
            'parse_mode': parse_mode
        }
        
        if reply_markup:
            payload['reply_markup'] = json.dumps(reply_markup)
        
        try:
            with self.telegram_http_semaphore:
                response = requests.post(url, json=payload, timeout=10)
            
            return response.status_code == 200 and response.json().get('ok', False)
            
        except Exception as e:
            logger.error(f"❌ Erro ao editar mensagem: {e}")
            return False
    
    def delete_message(
        self,
        token: str,
        chat_id: str,
        message_id: int
    ) -> bool:
        """
        Deleta uma mensagem.
        
        Args:
            token: Token do bot
            chat_id: ID do chat
            message_id: ID da mensagem a deletar
            
        Returns:
            bool: True se deletado com sucesso
        """
        base_url = f"https://api.telegram.org/bot{token}"
        url = f"{base_url}/deleteMessage"
        
        payload = {
            'chat_id': chat_id,
            'message_id': message_id
        }
        
        try:
            with self.telegram_http_semaphore:
                response = requests.post(url, json=payload, timeout=5)
            
            return response.status_code == 200 and response.json().get('ok', False)
            
        except Exception as e:
            logger.error(f"❌ Erro ao deletar mensagem: {e}")
            return False


def checkActiveFlow(config: Dict[str, Any]) -> bool:
    """
    Verifica se Flow Editor esta ativo e valido

    Args:
        config: Dicionario de configuracao do bot

    Returns:
        True se flow esta ativo E tem steps validos
        False caso contrario (inclui flow desabilitado, vazio ou invalido)
    """
    import json

    flow_enabled_raw = config.get('flow_enabled', False)

    if isinstance(flow_enabled_raw, str):
        flow_enabled = flow_enabled_raw.lower().strip() in ('true', '1', 'yes', 'on', 'enabled')
    elif isinstance(flow_enabled_raw, bool):
        flow_enabled = flow_enabled_raw
    elif isinstance(flow_enabled_raw, (int, float)):
        flow_enabled = bool(flow_enabled_raw)
    else:
        flow_enabled = False

    if not flow_enabled:
        return False

    flow_steps_raw = config.get('flow_steps', [])
    flow_steps = []

    if flow_steps_raw:
        if isinstance(flow_steps_raw, str):
            try:
                parsed = json.loads(flow_steps_raw)
                if isinstance(parsed, list):
                    flow_steps = parsed
                else:
                    logger.warning(f"flow_steps JSON nao e lista: {type(parsed)}")
                    flow_steps = []
            except (json.JSONDecodeError, TypeError) as e:
                logger.warning(f"Erro ao parsear flow_steps JSON: {e}")
                flow_steps = []
        elif isinstance(flow_steps_raw, list):
            flow_steps = flow_steps_raw
        else:
            logger.warning(f"flow_steps tem tipo inesperado: {type(flow_steps_raw)}")
            flow_steps = []

    is_active = flow_enabled is True and flow_steps and isinstance(flow_steps, list) and len(flow_steps) > 0

    if is_active:
        logger.info(f"Flow Editor ATIVO: {len(flow_steps)} steps configurados")
    else:
        logger.info(f"Flow Editor INATIVO: flow_enabled={flow_enabled}, steps_count={len(flow_steps)}")

    return is_active
