"""Renderiza a resposta do Atendimento IA usando o BotManager para enviar.

A cadência (delays) e a mídia vêm da API; nenhum preço/texto é fixado aqui.
Falhas de mídia ou reação são ignoradas — o texto do lead nunca é perdido.
"""
import logging
import os
from typing import Any, Callable, Dict, Optional
from urllib.parse import urlparse

import requests

from internal_logic.services.atendimento_ia_service import (
    AtendimentoIAConfig,
    extract_checkout_action,
)

logger = logging.getLogger(__name__)

MEDIA_TIMEOUT_SECONDS = 30


def download_media(config: AtendimentoIAConfig, media_url: str):
    """GET {base_url}{url}?key=<chave>. Devole (bytes, nome_do_arquivo)."""
    path = str(media_url or '').strip()
    if not path.startswith('/'):
        path = '/' + path
    url = f'{config.base_url}{path}'
    response = requests.get(
        url,
        params={'key': config.api_key},
        timeout=MEDIA_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    name = os.path.basename(urlparse(url).path) or 'media'
    return response.content, name


def render_reply(
    payload: Dict[str, Any],
    config: AtendimentoIAConfig,
    *,
    send_text: Callable[[str], Any],
    send_media: Callable[[str, bytes, str], Any],
    send_buttons: Callable[[list], Any],
    react: Callable[[str], Any],
    typing: Callable[[], Any],
    wait: Callable[[float], Any],
    download: Optional[Callable[[AtendimentoIAConfig, str], Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Executa a resposta na ordem do contrato e devolve a ação de checkout."""
    download = download or download_media
    bubbles = payload.get('bubbles') or []
    delays = payload.get('delays') or []

    for index, bubble in enumerate(bubbles):
        raw_delay = delays[index] if index < len(delays) else 0
        try:
            seconds = float(raw_delay)
        except (TypeError, ValueError):
            seconds = 0.0
        wait(max(0.0, seconds))
        typing()
        if str(bubble).strip():
            send_text(str(bubble))

    for item in payload.get('media') or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get('kind') or '').strip().lower()
        if kind not in ('photo', 'video'):
            continue
        try:
            content, name = download(config, str(item.get('url') or ''))
            send_media(kind, content, name)
        except Exception as exc:
            logger.warning(f'⚠️ [Atendimento IA] falha ao enviar mídia {kind}: {exc}')

    buttons = payload.get('buttons') or []
    if buttons:
        send_buttons(buttons)

    reaction = payload.get('reaction')
    if reaction:
        try:
            react(str(reaction))
        except Exception as exc:
            logger.warning(f'⚠️ [Atendimento IA] falha ao reagir: {exc}')

    return extract_checkout_action(payload)
