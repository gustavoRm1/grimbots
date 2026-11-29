"""Painel do bot: campos, toggle e health do Atendimento IA."""
from pathlib import Path

TEMPLATE = Path(__file__).resolve().parents[1] / 'templates' / 'bot_config.html'
ROUTES = Path(__file__).resolve().parents[1] / 'internal_logic' / 'blueprints' / 'dashboard' / 'routes.py'


def test_panel_exposes_fields_and_toggle():
    html = TEMPLATE.read_text(encoding='utf-8')
    assert "activeTab === 'atendimento_ia'" in html
    assert '@click="config.ai_enabled = !config.ai_enabled"' in html
    assert 'x-model="config.ai_base_url"' in html
    assert 'x-model="config.ai_bot_id"' in html
    assert 'x-model="config.ai_api_key"' in html
    assert '/ai-health' in html
    assert html.count('this.config.ai_enabled = data.ai_enabled || false') >= 2


def test_save_endpoint_persists_ai_fields():
    routes = ROUTES.read_text(encoding='utf-8')
    assert 'apply_config_fields(config, data)' in routes
    assert "def api_bot_ai_health(bot_id)" in routes


def test_flow_editors_warn_about_ai_mode():
    flow_editor = (TEMPLATE.parent / 'flow_editor.html').read_text(encoding='utf-8')
    html = TEMPLATE.read_text(encoding='utf-8')
    assert 'x-show="config.ai_enabled"' in html and 'Atendimento IA ativo' in html
    assert 'x-show="aiEnabled"' in flow_editor and 'Atendimento IA ativo' in flow_editor
