"""Add client-owned reusable email templates."""
from alembic import op
import sqlalchemy as sa

revision = '0018_email_templates'
down_revision = '0017_company_smtp'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('email_templates',
        sa.Column('company_id',sa.Integer(),sa.ForeignKey('companies.id'),primary_key=True),
        sa.Column('id',sa.String(32),primary_key=True),
        sa.Column('name',sa.String(120),nullable=False),
        sa.Column('subject',sa.String(200),nullable=False),
        sa.Column('body',sa.Text(),nullable=False),
        sa.Column('bcc_json',sa.Text(),nullable=False,server_default='[]'),
        sa.Column('active',sa.Integer(),nullable=False,server_default='1'),
        sa.Column('revision',sa.String(32),nullable=False),
        sa.Column('updated_at',sa.String(40),nullable=False),
        sa.CheckConstraint('active IN (0,1)',name='ck_email_templates_active'))


def downgrade():
    op.drop_table('email_templates')
