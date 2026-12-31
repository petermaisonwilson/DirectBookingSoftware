"""Durable tenant-scoped automation rules and exactly-once dispatch claims."""
from alembic import op
import sqlalchemy as sa

revision='0019_email_automation'
down_revision='0018_email_templates'
branch_labels=None
depends_on=None


def upgrade():
    op.create_table('email_automation_rules',
        sa.Column('company_id',sa.Integer(),primary_key=True),
        sa.Column('template_id',sa.String(32),primary_key=True),
        sa.Column('enabled',sa.Integer(),nullable=False,server_default='0'),
        sa.Column('settings_json',sa.Text(),nullable=False),
        sa.Column('activated_at',sa.String(40),nullable=False),
        sa.Column('event_watermark',sa.Integer(),nullable=False,server_default='0'),
        sa.ForeignKeyConstraint(['company_id','template_id'],['email_templates.company_id','email_templates.id']),
        sa.CheckConstraint('enabled IN (0,1)',name='ck_email_automation_enabled'))
    op.create_table('email_automation_dispatches',
        sa.Column('company_id',sa.Integer(),primary_key=True),
        sa.Column('template_id',sa.String(32),primary_key=True),
        sa.Column('reservation_id',sa.Integer(),primary_key=True),
        sa.Column('occurrence_key',sa.String(120),primary_key=True),
        sa.Column('reference',sa.String(32)),
        sa.Column('outcome',sa.String(20),nullable=False),
        sa.Column('result',sa.Text(),nullable=False),
        sa.Column('claimed_at',sa.String(40),nullable=False),
        sa.ForeignKeyConstraint(['company_id','template_id'],['email_templates.company_id','email_templates.id']))


def downgrade():
    op.drop_table('email_automation_dispatches')
    op.drop_table('email_automation_rules')
