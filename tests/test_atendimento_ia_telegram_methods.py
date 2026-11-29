"""Métodos Telegram extras usados pelo Atendimento IA."""
from unittest.mock import Mock, patch

from internal_logic.services.bot_messenger import BotMessenger


def _response(ok=True):
    response = Mock(status_code=200)
    response.json.return_value = {'ok': ok}
    return response


def test_send_chat_action_posts_typing():
    messenger = BotMessenger(max_concurrent=1)
    with patch('internal_logic.services.bot_messenger.requests.post', return_value=_response()) as post:
        assert messenger.send_chat_action('tok', '999', 'typing') is True

    assert post.call_args.args[0] == 'https://api.telegram.org/bottok/sendChatAction'
    assert post.call_args.kwargs['json'] == {'chat_id': '999', 'action': 'typing'}


def test_send_reaction_posts_emoji_reaction():
    messenger = BotMessenger(max_concurrent=1)
    with patch('internal_logic.services.bot_messenger.requests.post', return_value=_response()) as post:
        assert messenger.send_reaction('tok', '999', 42, '❤') is True

    assert post.call_args.args[0] == 'https://api.telegram.org/bottok/setMessageReaction'
    assert post.call_args.kwargs['json'] == {
        'chat_id': '999',
        'message_id': 42,
        'reaction': [{'type': 'emoji', 'emoji': '❤'}],
    }


def test_send_reaction_returns_false_on_telegram_error():
    messenger = BotMessenger(max_concurrent=1)
    with patch('internal_logic.services.bot_messenger.requests.post', return_value=_response(False)):
        assert messenger.send_reaction('tok', '999', 42, '❤') is False
