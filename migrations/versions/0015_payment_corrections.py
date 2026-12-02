"""Append-only payment voids; original receipts remain intact."""
from alembic import op
import sqlalchemy as sa

revision = '0015_payment_corrections'
down_revision = '0014_finite_reservation_money'
branch_labels = None
depends_on = None


def upgrade():
    op.create_index('uq_payment_correction_owner', 'booking_payments',
                    ['company_id', 'booking_id', 'reservation_id', 'id'], unique=True)
    op.create_table('booking_payment_voids',
        sa.Column('payment_id', sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column('company_id', sa.Integer(), nullable=False),
        sa.Column('booking_id', sa.Integer(), nullable=False),
        sa.Column('reservation_id', sa.Integer(), nullable=False),
        sa.Column('replacement_payment_id', sa.Integer(), nullable=True, unique=True),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('created_by_user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('created_at', sa.String(40), nullable=False),
        sa.CheckConstraint("trim(reason) <> ''", name='ck_payment_void_reason'),
        sa.CheckConstraint('replacement_payment_id IS NULL OR replacement_payment_id <> payment_id', name='ck_payment_void_replacement'),
        sa.ForeignKeyConstraint(['company_id','booking_id','reservation_id','payment_id'],
            ['booking_payments.company_id','booking_payments.booking_id','booking_payments.reservation_id','booking_payments.id'], name='fk_payment_void_owner'),
        sa.ForeignKeyConstraint(['company_id','booking_id','reservation_id','replacement_payment_id'],
            ['booking_payments.company_id','booking_payments.booking_id','booking_payments.reservation_id','booking_payments.id'], name='fk_payment_replacement_owner'))
    if op.get_bind().dialect.name == 'postgresql':
        op.execute('CREATE TRIGGER payment_void_immutable BEFORE UPDATE OR DELETE ON booking_payment_voids '
                   'FOR EACH ROW EXECUTE FUNCTION reservation_history_reject_mutation()')
    else:
        for action in ('UPDATE','DELETE'):
            op.execute(f"CREATE TRIGGER payment_void_no_{action.lower()} BEFORE {action} ON booking_payment_voids "
                       "BEGIN SELECT RAISE(ABORT, 'Payment corrections are append-only'); END")


def downgrade():
    if op.get_bind().execute(sa.text('SELECT payment_id FROM booking_payment_voids LIMIT 1')).first():
        raise RuntimeError('Payment corrections exist; restore a verified backup rather than remove their history')
    op.drop_table('booking_payment_voids')
    op.drop_index('uq_payment_correction_owner', table_name='booking_payments')
