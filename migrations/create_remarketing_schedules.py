#!/usr/bin/env python
"""
Migração: tabela remarketing_schedules + coluna schedule_id em remarketing_campaigns
Data: 2026-12-10

Cria a estrutura das séries de remarketing recorrente ("todos os dias").

Idempotente: pode rodar quantas vezes quiser.

Uso:
    python migrations/create_remarketing_schedules.py            # aplica
    python migrations/create_remarketing_schedules.py --check    # só verifica
    python migrations/create_remarketing_schedules.py --rollback  # desfaz (DROP)

Rollback APAGA as séries cadastradas. As campanhas já disparadas continuam
intactas: elas vivem em remarketing_campaigns e só perdem o vínculo schedule_id.
"""

import os
import sys
import logging
from pathlib import Path

from flask import Flask
from dotenv import load_dotenv
from sqlalchemy import inspect, text

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

load_dotenv(BASE_DIR / '.env')

from internal_logic.core.models import db  # noqa: E402

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

TABELA = 'remarketing_schedules'
COLUNA = 'schedule_id'

DDL_POSTGRES = """
CREATE TABLE IF NOT EXISTS remarketing_schedules (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    bot_id INTEGER NOT NULL REFERENCES bots(id) ON DELETE CASCADE,
    group_id VARCHAR(50),
    name VARCHAR(200) NOT NULL,
    payload JSON NOT NULL DEFAULT '{}'::json,
    time_local VARCHAR(5) NOT NULL,
    weekdays JSON NOT NULL DEFAULT '[0,1,2,3,4,5,6]'::json,
    status VARCHAR(16) NOT NULL DEFAULT 'active',
    next_run_at TIMESTAMP NOT NULL,
    last_run_at TIMESTAMP,
    last_campaign_id INTEGER,
    runs_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP NOT NULL DEFAULT NOW()
)
"""

DDL_SQLITE = """
CREATE TABLE IF NOT EXISTS remarketing_schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    bot_id INTEGER NOT NULL,
    group_id VARCHAR(50),
    name VARCHAR(200) NOT NULL,
    payload JSON NOT NULL DEFAULT '{}',
    time_local VARCHAR(5) NOT NULL,
    weekdays JSON NOT NULL DEFAULT '[0,1,2,3,4,5,6]',
    status VARCHAR(16) NOT NULL DEFAULT 'active',
    next_run_at TIMESTAMP NOT NULL,
    last_run_at TIMESTAMP,
    last_campaign_id INTEGER,
    runs_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""

INDICES = [
    ('idx_rm_sched_due', 'remarketing_schedules', 'next_run_at, status'),
    ('idx_rm_sched_user', 'remarketing_schedules', 'user_id, status'),
    ('idx_rm_sched_bot', 'remarketing_schedules', 'bot_id'),
    ('idx_rm_sched_group', 'remarketing_schedules', 'group_id'),
    ('idx_rm_campaign_schedule', 'remarketing_campaigns', 'schedule_id'),
]


def _criar_app():
    app = Flask(__name__)
    url = os.environ.get('DATABASE_URL')
    if not url:
        db_path = BASE_DIR / 'instance' / 'saas_bot_manager.db'
        db_path.parent.mkdir(parents=True, exist_ok=True)
        url = 'sqlite:///%s' % db_path
    app.config['SQLALCHEMY_DATABASE_URI'] = url
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    db.init_app(app)
    return app


def _existe_tabela(inspector, nome):
    return nome in inspector.get_table_names()


def _existe_coluna(inspector, tabela, coluna):
    if not _existe_tabela(inspector, tabela):
        return False
    return coluna in [c['name'] for c in inspector.get_columns(tabela)]


def aplicar():
    app = _criar_app()
    with app.app_context():
        dialect = db.engine.dialect.name
        logger.info('Banco: %s', dialect)

        inspector = inspect(db.engine)
        tem_tabela = _existe_tabela(inspector, TABELA)
        tem_coluna = _existe_coluna(inspector, 'remarketing_campaigns', COLUNA)

        if tem_tabela and tem_coluna:
            logger.info('Nada a fazer: tabela e coluna já existem (idempotente)')
            return True

        if not tem_tabela:
            logger.info('Criando tabela %s', TABELA)
            db.session.execute(text(DDL_POSTGRES if dialect == 'postgresql' else DDL_SQLITE))
            db.session.commit()

        if not tem_coluna:
            logger.info('Adicionando coluna %s em remarketing_campaigns', COLUNA)
            db.session.execute(text(
                'ALTER TABLE remarketing_campaigns ADD COLUMN schedule_id INTEGER'
            ))
            db.session.commit()

        for nome, tabela, colunas in INDICES:
            try:
                db.session.execute(text(
                    'CREATE INDEX IF NOT EXISTS %s ON %s(%s)' % (nome, tabela, colunas)
                ))
                db.session.commit()
                logger.info('Index %s ok', nome)
            except Exception as erro:
                db.session.rollback()
                logger.warning('Index %s nao criado: %s', nome, erro)

        inspector = inspect(db.engine)
        assert _existe_tabela(inspector, TABELA), 'tabela nao criada'
        assert _existe_coluna(inspector, 'remarketing_campaigns', COLUNA), 'coluna nao criada'
        logger.info('Migração aplicada com sucesso')
        return True


def verificar():
    app = _criar_app()
    with app.app_context():
        inspector = inspect(db.engine)
        tem_tabela = _existe_tabela(inspector, TABELA)
        tem_coluna = _existe_coluna(inspector, 'remarketing_campaigns', COLUNA)
        logger.info('tabela %s: %s', TABELA, 'OK' if tem_tabela else 'AUSENTE')
        logger.info('coluna %s: %s', COLUNA, 'OK' if tem_coluna else 'AUSENTE')
        if tem_tabela:
            total = db.session.execute(
                text('SELECT COUNT(*) FROM remarketing_schedules')
            ).scalar()
            logger.info('séries cadastradas: %s', total)
        return tem_tabela and tem_coluna


def rollback():
    app = _criar_app()
    with app.app_context():
        inspector = inspect(db.engine)
        if _existe_coluna(inspector, 'remarketing_campaigns', COLUNA):
            logger.info('Removendo coluna %s', COLUNA)
            db.session.execute(text(
                'ALTER TABLE remarketing_campaigns DROP COLUMN schedule_id'
            ))
            db.session.commit()
        if _existe_tabela(inspector, TABELA):
            logger.info('Removendo tabela %s', TABELA)
            db.session.execute(text('DROP TABLE remarketing_schedules'))
            db.session.commit()
        logger.info('Rollback concluído')
        return True


if __name__ == '__main__':
    argumento = sys.argv[1] if len(sys.argv) > 1 else ''
    if argumento == '--rollback':
        rollback()
    elif argumento == '--check':
        sys.exit(0 if verificar() else 1)
    else:
        aplicar()
