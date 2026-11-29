#!/usr/bin/env python3
"""Migration idempotente: colunas do Atendimento IA (bot_configs + payments).

Executar uma vez na VPS após o deploy:
    cd /root/grimbots && python3 migrations/add_atendimento_ia.py
"""
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import inspect, text

logger = logging.getLogger(__name__)

BOT_COLUMNS = {
    'ai_enabled': 'BOOLEAN DEFAULT FALSE',
    'ai_base_url': 'TEXT',
    'ai_bot_id': 'VARCHAR(100)',
    '_ai_api_key': 'TEXT',
}
PAYMENT_COLUMNS = {
    'ai_offer_id': 'VARCHAR(120)',
    'ai_amount_cents': 'INTEGER',
    'ai_purchase_reported': 'BOOLEAN DEFAULT FALSE',
}
INDEXES = (
    ('idx_bot_configs_ai_enabled', 'bot_configs', 'ai_enabled'),
    ('idx_payments_ai_offer_id', 'payments', 'ai_offer_id'),
    ('idx_payments_ai_purchase_reported', 'payments', 'ai_purchase_reported'),
)


def apply(engine) -> bool:
    """Adiciona colunas/índices faltantes; seguro para reexecutar."""
    inspector = inspect(engine)
    existing = {
        table: {col['name'] for col in inspector.get_columns(table)}
        for table in ('bot_configs', 'payments')
    }

    with engine.begin() as conn:
        for table, columns in (('bot_configs', BOT_COLUMNS), ('payments', PAYMENT_COLUMNS)):
            for name, definition in columns.items():
                if name in existing[table]:
                    continue
                conn.execute(text(f'ALTER TABLE {table} ADD COLUMN {name} {definition}'))
                print(f'✅ {table}.{name} adicionado')

        for name, table, column in INDEXES:
            conn.execute(text(f'CREATE INDEX IF NOT EXISTS {name} ON {table}({column})'))
    return True


def migrate():
    from app import app
    from internal_logic.core.extensions import db
    with app.app_context():
        dialect = db.engine.dialect.name
        print(f'🔄 Database detectado: {dialect}')
        result = apply(db.engine)
        print('✅ Migration Atendimento IA concluída' if result else '❌ Migration falhou')
        return result


if __name__ == '__main__':
    sys.exit(0 if migrate() else 1)
