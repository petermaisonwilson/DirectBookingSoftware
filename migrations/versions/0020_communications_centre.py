"""Tenant-level automation pause; existing rule settings remain intact."""
from alembic import op
import sqlalchemy as sa

revision='0020_communications_centre'
down_revision='0019_email_automation'
branch_labels=None
depends_on=None


def upgrade():
    op.create_table('company_email_automation',
        sa.Column('company_id',sa.Integer(),sa.ForeignKey('companies.id'),primary_key=True),
        sa.Column('paused',sa.Integer(),nullable=False,server_default='0'),
        sa.CheckConstraint('paused IN (0,1)',name='ck_company_email_automation_paused'))


def downgrade():
    op.drop_table('company_email_automation')
