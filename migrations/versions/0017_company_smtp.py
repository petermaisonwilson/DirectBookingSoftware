"""Encrypted client SMTP settings; no existing data is rewritten."""
from alembic import op
import sqlalchemy as sa

revision = '0017_company_smtp'
down_revision = '0016_font_preferences'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('company_smtp_settings',
        sa.Column('company_id',sa.Integer(),sa.ForeignKey('companies.id'),primary_key=True),
        sa.Column('host',sa.String(253),nullable=False),
        sa.Column('port',sa.Integer(),nullable=False),
        sa.Column('tls_mode',sa.String(12),nullable=False),
        sa.Column('sender',sa.String(254),nullable=False),
        sa.Column('username',sa.String(320),nullable=False),
        sa.Column('password_ciphertext',sa.Text(),nullable=False),
        sa.Column('enabled',sa.Integer(),nullable=False,server_default='0'),
        sa.Column('revision',sa.String(32),nullable=False),
        sa.Column('updated_at',sa.String(40),nullable=False),
        sa.CheckConstraint('enabled IN (0,1)',name='ck_company_smtp_enabled'))


def downgrade():
    op.drop_table('company_smtp_settings')
