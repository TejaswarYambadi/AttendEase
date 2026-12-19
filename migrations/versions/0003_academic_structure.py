"""Academic structure: academic years, terms and classrooms.

Revision ID: 0003_academic_structure
Revises: 0002_admin_role
Create Date: 2026-12-19

Additive only. Creates the `academic_year`, `term` and `classroom` tables and
adds two nullable columns to `course` (`term_id`, `classroom_id`, each with a
named foreign key and an index). Existing courses keep both as NULL, which the
app shows as "Unassigned term"; no existing row is changed.

On SQLite the `course` change runs in batch mode (Alembic copies the table into
a new one with the extra columns); data is preserved.

downgrade() drops the two course columns and the three new tables, losing every
year, term and classroom and every course's term/classroom link. Back up first.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0003_academic_structure'
down_revision = '0002_admin_role'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('academic_year',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=50), nullable=False),
    sa.Column('start_date', sa.Date(), nullable=False),
    sa.Column('end_date', sa.Date(), nullable=False),
    sa.Column('is_archived', sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name')
    )
    op.create_table('classroom',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=50), nullable=False),
    sa.Column('building', sa.String(length=100), nullable=True),
    sa.Column('capacity', sa.Integer(), nullable=True),
    sa.Column('is_archived', sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name')
    )
    op.create_table('term',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('academic_year_id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=50), nullable=False),
    sa.Column('start_date', sa.Date(), nullable=False),
    sa.Column('end_date', sa.Date(), nullable=False),
    sa.Column('is_current', sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column('is_archived', sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['academic_year_id'], ['academic_year.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('academic_year_id', 'name', name='uq_term_year_name')
    )
    with op.batch_alter_table('course', schema=None) as batch_op:
        batch_op.add_column(sa.Column('term_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('classroom_id', sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f('ix_course_term_id'), ['term_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_course_classroom_id'), ['classroom_id'], unique=False)
        batch_op.create_foreign_key('fk_course_term_id_term', 'term', ['term_id'], ['id'])
        batch_op.create_foreign_key('fk_course_classroom_id_classroom', 'classroom', ['classroom_id'], ['id'])


def downgrade():
    # Loses every academic year, term and classroom and all course links to them. Back up first.
    with op.batch_alter_table('course', schema=None) as batch_op:
        batch_op.drop_constraint('fk_course_classroom_id_classroom', type_='foreignkey')
        batch_op.drop_constraint('fk_course_term_id_term', type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_course_classroom_id'))
        batch_op.drop_index(batch_op.f('ix_course_term_id'))
        batch_op.drop_column('classroom_id')
        batch_op.drop_column('term_id')
    op.drop_table('term')
    op.drop_table('classroom')
    op.drop_table('academic_year')
