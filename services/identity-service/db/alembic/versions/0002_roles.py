"""Populate the initial role catalog using version-local table definitions."""
from uuid import uuid4
from alembic import op
import sqlalchemy as sa

revision = '0002_roles'
down_revision = '0001_identity'
branch_labels = depends_on = None

GROUPS = [('customer', 'clients', 'Клиенты'),
 ('restaurant_staff', 'management', 'Управление'),
 ('restaurant_staff', 'hall', 'Зал'),
 ('restaurant_staff', 'warehouse', 'Склад'),
 ('office_staff', 'leadership', 'Руководство'),
 ('office_staff', 'finance', 'Бухгалтерия'),
 ('office_staff', 'planning', 'ПЭО'),
 ('office_staff', 'hr', 'Кадры'),
 ('office_staff', 'quality', 'Качество'),
 ('office_staff', 'menu', 'Меню'),
 ('office_staff', 'technical', 'Технический отдел')]

ROLES = [('customer', 'Клиент', False, 'clients'),
 ('manager', 'Управляющий', True, 'management'),
 ('shift_admin', 'Администратор смены', False, 'management'),
 ('host', 'Хостес', False, 'hall'),
 ('waiter', 'Официант', False, 'hall'),
 ('storekeeper', 'Кладовщик', False, 'warehouse'),
 ('director', 'Генеральный директор', True, 'leadership'),
 ('accountant', 'Бухгалтер', True, 'finance'),
 ('chief_accountant', 'Главный бухгалтер', True, 'finance'),
 ('economist', 'Экономист', False, 'planning'),
 ('planning_head', 'Руководитель ПЭО', False, 'planning'),
 ('hr_specialist', 'Кадровый специалист', False, 'hr'),
 ('hr_head', 'Руководитель кадров', False, 'hr'),
 ('quality_specialist', 'Специалист качества', False, 'quality'),
 ('quality_head', 'Руководитель качества', False, 'quality'),
 ('brand_chef', 'Бренд-шеф', False, 'menu'),
 ('support', 'Поддержка', False, 'technical'),
 ('sysadmin', 'Сисадмин', True, 'technical')]

PERMISSIONS = [('analytics:read', 'analytics:read'),
 ('assignments:manage', 'assignments:manage'),
 ('booking:write', 'booking:write'),
 ('budget:approve', 'budget:approve'),
 ('budget:write', 'budget:write'),
 ('discount:apply', 'discount:apply'),
 ('finance:approve', 'finance:approve'),
 ('finance:read', 'finance:read'),
 ('finance:write', 'finance:write'),
 ('inventory:write', 'inventory:write'),
 ('keys:rotate', 'keys:rotate'),
 ('menu:read', 'menu:read'),
 ('menu:write', 'menu:write'),
 ('operations:read', 'operations:read'),
 ('order:create', 'order:create'),
 ('order:read', 'order:read'),
 ('order:update', 'order:update'),
 ('payment:accept', 'payment:accept'),
 ('quality:assign', 'quality:assign'),
 ('quality:write', 'quality:write'),
 ('refund:approve', 'refund:approve'),
 ('schedule:write', 'schedule:write'),
 ('sessions:revoke', 'sessions:revoke'),
 ('staff:approve', 'staff:approve'),
 ('staff:write', 'staff:write'),
 ('support:write', 'support:write'),
 ('users:manage', 'users:manage')]

ROLE_PERMISSIONS = [('menu:read', 'customer'),
 ('order:create', 'customer'),
 ('order:read', 'customer'),
 ('booking:write', 'customer'),
 ('menu:read', 'host'),
 ('booking:write', 'host'),
 ('menu:read', 'waiter'),
 ('order:create', 'waiter'),
 ('order:read', 'waiter'),
 ('order:update', 'waiter'),
 ('menu:read', 'manager'),
 ('order:read', 'manager'),
 ('order:update', 'manager'),
 ('booking:write', 'manager'),
 ('schedule:write', 'manager'),
 ('operations:read', 'manager'),
 ('menu:read', 'shift_admin'),
 ('order:read', 'shift_admin'),
 ('order:update', 'shift_admin'),
 ('booking:write', 'shift_admin'),
 ('inventory:write', 'storekeeper'),
 ('analytics:read', 'director'),
 ('finance:read', 'accountant'),
 ('finance:write', 'accountant'),
 ('finance:read', 'chief_accountant'),
 ('finance:write', 'chief_accountant'),
 ('finance:approve', 'chief_accountant'),
 ('budget:write', 'economist'),
 ('budget:write', 'planning_head'),
 ('budget:approve', 'planning_head'),
 ('staff:write', 'hr_specialist'),
 ('staff:write', 'hr_head'),
 ('staff:approve', 'hr_head'),
 ('quality:write', 'quality_specialist'),
 ('quality:write', 'quality_head'),
 ('quality:assign', 'quality_head'),
 ('menu:read', 'brand_chef'),
 ('menu:write', 'brand_chef'),
 ('support:write', 'support'),
 ('support:write', 'sysadmin'),
 ('assignments:manage', 'sysadmin'),
 ('sessions:revoke', 'sysadmin'),
 ('keys:rotate', 'sysadmin'),
 ('users:manage', 'sysadmin')]


def upgrade() -> None:
    contexts = sa.table('contexts', sa.column('code', sa.Text()), schema='identity')
    groups = sa.table('role_groups', sa.column('id', sa.Uuid()),
                      sa.column('context', sa.Text()), sa.column('code', sa.Text()),
                      sa.column('name', sa.Text()), schema='identity')
    roles = sa.table('roles', sa.column('id', sa.Uuid()), sa.column('group_id', sa.Uuid()),
                     sa.column('context', sa.Text()), sa.column('code', sa.Text()),
                     sa.column('name', sa.Text()), sa.column('requires_mfa', sa.Boolean()),
                     schema='identity')
    permissions = sa.table('permissions', sa.column('code', sa.Text()),
                           sa.column('description', sa.Text()), schema='identity')
    role_permissions = sa.table('role_permissions', sa.column('role_id', sa.Uuid()),
                                sa.column('permission_code', sa.Text()), schema='identity')
    group_ids = {code: uuid4() for _, code, _ in GROUPS}
    group_contexts = {code: context for context, code, _ in GROUPS}
    role_ids = {code: uuid4() for code, _, _, _ in ROLES}
    op.bulk_insert(contexts, [{'code': value} for value in
                             ('customer', 'restaurant_staff', 'office_staff')])
    op.bulk_insert(groups, [dict(id=group_ids[code], context=context, code=code, name=name)
                           for context, code, name in GROUPS])
    op.bulk_insert(roles, [dict(id=role_ids[code], group_id=group_ids[group],
                               context=group_contexts[group], code=code, name=name,
                               requires_mfa=mfa) for code, name, mfa, group in ROLES])
    op.bulk_insert(permissions, [dict(code=code, description=description)
                                for code, description in PERMISSIONS])
    op.bulk_insert(role_permissions, [dict(role_id=role_ids[role], permission_code=permission)
                                     for permission, role in ROLE_PERMISSIONS])


def downgrade() -> None:
    raise RuntimeError('Role catalog may have live assignments; destructive downgrade is disabled')
