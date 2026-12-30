"""Independent, tenant-owned system/document and email font preferences."""
from alembic import op
import sqlalchemy as sa

revision = '0016_font_preferences'
down_revision = '0015_payment_corrections'
branch_labels = None
depends_on = None


def upgrade():
    for name in ('system_font', 'email_font'):
        op.add_column('companies', sa.Column(name, sa.String(40), nullable=False, server_default='Arial'))


def downgrade():
    for name in ('email_font', 'system_font'):
        op.drop_column('companies', name)
