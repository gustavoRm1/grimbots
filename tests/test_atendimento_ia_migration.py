"""Migração idempotente das colunas do Atendimento IA."""
import importlib.util
from pathlib import Path

from sqlalchemy import create_engine, inspect, text

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    'migration_atendimento_ia', ROOT / 'migrations' / 'add_atendimento_ia.py'
)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


def _engine():
    engine = create_engine('sqlite://')
    with engine.begin() as conn:
        conn.execute(text('CREATE TABLE bot_configs (id INTEGER PRIMARY KEY)'))
        conn.execute(text('CREATE TABLE payments (id INTEGER PRIMARY KEY)'))
    return engine


def test_apply_adds_all_columns_and_indexes():
    engine = _engine()
    assert migration.apply(engine) is True
    inspector = inspect(engine)

    bot_columns = {c['name'] for c in inspector.get_columns('bot_configs')}
    assert {'ai_enabled', 'ai_base_url', 'ai_bot_id', '_ai_api_key'} <= bot_columns

    payment_columns = {c['name'] for c in inspector.get_columns('payments')}
    assert {'ai_offer_id', 'ai_amount_cents', 'ai_purchase_reported'} <= payment_columns

    indexes = {i['name'] for i in inspector.get_indexes('payments')}
    assert 'idx_payments_ai_offer_id' in indexes
    assert 'idx_payments_ai_purchase_reported' in indexes


def test_apply_is_idempotent():
    engine = _engine()
    assert migration.apply(engine) is True
    assert migration.apply(engine) is True

    inspector = inspect(engine)
    assert len(inspector.get_columns('bot_configs')) == 5
    assert len(inspector.get_columns('payments')) == 4


def test_migration_uses_extensions_db():
    source = (ROOT / 'migrations' / 'add_atendimento_ia.py').read_text(encoding='utf-8')
    assert 'from internal_logic.core.extensions import db' in source
    assert 'from app import app, db' not in source
