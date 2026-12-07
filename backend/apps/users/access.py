from django.db.models import Q

from .models import User


SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
IC_CASES_ROLES = {User.Role.IC_CASES, User.Role.IC_CASES_2IC}
READ_ONLY_COMMAND_ROLES = {User.Role.ADJ, User.Role.CORPS_CMD}
TODO_BATTALION_MANAGER_ROLES = {User.Role.ADMIN, User.Role.ADJ}
TODO_CORPS_MANAGER_ROLES = {User.Role.SEC_CORPS_CMD}


def can_manage_battalion_todos(user):
    return bool(
        user
        and user.is_authenticated
        and (
            user.is_superuser
            or user.role in TODO_BATTALION_MANAGER_ROLES
        )
        and (
            user.is_superuser
            or (
                user.battalion_id
                and not (user.role == User.Role.ADMIN and is_hqs_admin(user))
            )
        )
    )


def can_manage_corps_todos(user):
    return bool(
        user
        and user.is_authenticated
        and (user.is_superuser or user.role in TODO_CORPS_MANAGER_ROLES)
    )
BATTALION_COMMAND_ROLES = {
    User.Role.ADMIN,
    User.Role.CO,
    User.Role.OC,
    User.Role.HOB,
    User.Role.ADJ,
    User.Role.TWO_IC,
}
UNIT_COMMAND_ROLES = {
    User.Role.ADJ,
    User.Role.CO,
    User.Role.TWO_IC,
    User.Role.COMMANDANT,
    User.Role.CI,
    User.Role.SI,
}
UNIT_LEVEL_ROLES = UNIT_COMMAND_ROLES | {User.Role.DOCUS_CLERK}
DETACHMENT_ATTACHMENT_ROLES = {
    User.Role.DETACHMENT,
    User.Role.DET_CMD,
    User.Role.PLT_CMD,
    User.Role.DET_TWO_IC,
}
COMPANY_COMMAND_ROLES = {User.Role.CO, User.Role.COMPANY_CMD, User.Role.OC}
COMPANY_USER_MANAGER_ROLES = {User.Role.COMPANY_CMD, User.Role.PLT_CMD}
DETACHMENT_USER_MANAGER_ROLES = {User.Role.DETACHMENT, User.Role.DET_CMD}


def is_ic_cases_user(user):
    return bool(user and user.is_authenticated and user.role in IC_CASES_ROLES)


def is_corps_commander(user):
    return bool(user and user.is_authenticated and user.role == User.Role.CORPS_CMD)


def is_hqs_admin(user):
    return bool(
        user
        and user.is_authenticated
        and user.role in {
            User.Role.ADMIN,
            User.Role.MPC_HQS,
            User.Role.SO1_OPS,
            User.Role.SO2_OPS,
        }
        and user.battalion is not None
        and getattr(user.battalion, "battalion_type", None) == "hqs"
    )


def is_admin_hqs(user):
    return bool(
        user
        and user.is_authenticated
        and user.role == User.Role.ADMIN
        and user.battalion is not None
        and getattr(user.battalion, "battalion_type", None) == "hqs"
    )


def has_global_read_access(user):
    return bool(
        user
        and user.is_authenticated
        and (user.is_superuser or is_corps_commander(user) or is_hqs_admin(user))
    )


def is_battalion_admin(user):
    return bool(
        user
        and user.is_authenticated
        and user.role == User.Role.ADMIN
        and user.battalion_id
        and not is_hqs_admin(user)
    )


def is_battalion_command(user):
    return bool(
        user
        and user.is_authenticated
        and user.battalion_id
        and user.role in BATTALION_COMMAND_ROLES
        and not (user.role in UNIT_COMMAND_ROLES and user.unit_id)
        and not is_hqs_admin(user)
    )


def is_detachment_ic(user):
    return bool(
        user
        and user.is_authenticated
        and user.role in DETACHMENT_ATTACHMENT_ROLES
    )


def user_company_id(user):
    return getattr(user, "company_id", None) or getattr(
        getattr(user, "detachment", None), "company_id", None
    )


def is_scoped_to_company(user):
    return bool(
        user
        and user.is_authenticated
        and user.role in {User.Role.OC, User.Role.TWO_IC}
        and user_company_id(user)
    )


def ic_cases_scope_q(user):
    if not is_ic_cases_user(user):
        return Q(pk__in=[])
    if user.detachment_id:
        company_id = user_company_id(user)
        assigned_scope = (
            Q(assigned_to__detachment_id=user.detachment_id)
            | Q(assigned_team__detachment_id=user.detachment_id)
        )
        no_assignment = Q(assigned_to__isnull=True, assigned_team__isnull=True)
        valid_battalion = (
            Q(tasked_battalion__isnull=True)
            | Q(tasked_battalion_id=user.battalion_id)
        )
        return (
            (
                (
                    Q(tasked_detachment_id=user.detachment_id)
                    & (no_assignment | assigned_scope)
                )
                | (
                    Q(
                        tasked_detachment__isnull=True,
                        tasked_company_id=company_id,
                    )
                    & assigned_scope
                )
            ) & valid_battalion
            | Q(
                tasked_battalion__isnull=True,
                tasked_company__isnull=True,
                tasked_detachment__isnull=True,
            ) & assigned_scope
        )
    if user.company_id:
        company_id = user.company_id
        assigned_scope = (
            Q(assigned_to__company_id=company_id)
            | Q(assigned_to__detachment__company_id=company_id)
            | Q(assigned_team__detachment__company_id=company_id)
        )
        no_assignment = Q(assigned_to__isnull=True, assigned_team__isnull=True)
        valid_battalion = (
            Q(tasked_battalion__isnull=True)
            | Q(tasked_battalion_id=user.battalion_id)
        )
        return (
            (
                (
                    Q(tasked_company_id=company_id)
                    | Q(tasked_detachment__company_id=company_id)
                )
                & valid_battalion
                & (no_assignment | assigned_scope)
            )
            | Q(
                tasked_battalion__isnull=True,
                tasked_company__isnull=True,
                tasked_detachment__isnull=True,
            ) & assigned_scope
        )
    if user.battalion_id:
        assigned_scope = (
            Q(assigned_to__battalion_id=user.battalion_id)
            | Q(assigned_to__company__battalion_id=user.battalion_id)
            | Q(assigned_to__detachment__company__battalion_id=user.battalion_id)
            | Q(assigned_team__battalion_id=user.battalion_id)
            | Q(assigned_team__detachment__company__battalion_id=user.battalion_id)
        )
        no_assignment = Q(assigned_to__isnull=True, assigned_team__isnull=True)
        return (
            (
                (
                    Q(tasked_battalion_id=user.battalion_id)
                    | Q(tasked_company__battalion_id=user.battalion_id)
                    | Q(tasked_detachment__company__battalion_id=user.battalion_id)
                )
                & (no_assignment | assigned_scope)
            )
            | Q(
                tasked_battalion__isnull=True,
                tasked_company__isnull=True,
                tasked_detachment__isnull=True,
            ) & assigned_scope
        )
    return Q(pk__in=[])


def is_company_command(user):
    return bool(
        user
        and user.is_authenticated
        and user.role in COMPANY_COMMAND_ROLES
        and user_company_id(user)
    )


def company_case_scope_q(user):
    company_id = user_company_id(user)
    if not company_id:
        return Q(pk__in=[])
    return (
        Q(tasked_company_id=company_id)
        | Q(tasked_detachment__company_id=company_id)
        | Q(assigned_to__company_id=company_id)
        | Q(assigned_to__detachment__company_id=company_id)
        | Q(assigned_team__detachment__company_id=company_id)
    )


def is_company_user_manager(user):
    return bool(
        user
        and user.is_authenticated
        and user.role in COMPANY_USER_MANAGER_ROLES
        and user.detachment_id
        and getattr(getattr(user, "detachment", None), "company_id", None)
    )


def is_detachment_user_manager(user):
    return bool(
        user
        and user.is_authenticated
        and user.role in DETACHMENT_USER_MANAGER_ROLES
        and user.detachment_id
    )


def can_upload_case_attachments(user, case_obj):
    if not user or not user.is_authenticated or not case_obj:
        return False
    if user.is_superuser:
        return True
    if user.role in DETACHMENT_ATTACHMENT_ROLES:
        return bool(
            user.detachment_id
            and case_obj.tasked_detachment_id == user.detachment_id
        )
    if user.role in {User.Role.CO, User.Role.OC}:
        user_company_id = getattr(getattr(user, "detachment", None), "company_id", None)
        case_company_id = (
            getattr(case_obj, "tasked_company_id", None)
            or getattr(getattr(case_obj, "tasked_detachment", None), "company_id", None)
        )
        return bool(user_company_id and user_company_id == case_company_id)
    return False


def is_docus_clerk(user):
    return bool(user and user.is_authenticated and user.role == User.Role.DOCUS_CLERK and user.unit_id)


def is_unit_level_case_viewer(user):
    return bool(user and user.is_authenticated and user.role in UNIT_LEVEL_ROLES and user.unit_id)


def is_command_read_only(user):
    return bool(user and user.is_authenticated and user.role in READ_ONLY_COMMAND_ROLES)


def command_read_only_message(user):
    if user and user.role == User.Role.CORPS_CMD:
        return "Corps Commander has read-only command oversight access."
    return "Adjutant has read-only access to battalion information."


def should_block_command_write(user, method):
    return is_command_read_only(user) and method not in SAFE_METHODS


def battalion_scope_q(user, battalion_field=None, unit_field=None, detachment_field=None):
    terms = []
    battalion_id = getattr(user, "battalion_id", None)
    if not battalion_id:
        return Q(pk__in=[])
    if battalion_field:
        terms.append(Q(**{battalion_field: battalion_id}))
    if unit_field:
        terms.append(Q(**{f"{unit_field}__battalion_id": battalion_id}))
    if detachment_field:
        terms.append(Q(**{f"{detachment_field}__company__battalion_id": battalion_id}))
    if not terms:
        return Q(pk__in=[])
    query = terms[0]
    for term in terms[1:]:
        query |= term
    return query


def unit_case_scope_q(user):
    unit_id = getattr(user, "unit_id", None)
    if not unit_id:
        return Q(pk__in=[])
    return (
        Q(accused_unit_id=unit_id)
        | Q(accused_entries__unit_id=unit_id)
        | Q(accused_unit__isnull=True, submitting_unit_id=unit_id)
    )
