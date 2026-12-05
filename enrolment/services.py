from django.db.models import Exists, OuterRef

from core.signals import register_service_signal
from social_protection.models import Beneficiary, GroupBeneficiary

from enrolment.candidate_sources import GROUP_SOURCE, INDIVIDUAL_SOURCE
from enrolment.criteria import load_enrolment_phase
from enrolment.ranking import rank_and_cap_queryset
from enrolment.apps import EnrolmentConfig


def build_individual_enrolment_queryset(
    custom_filters, benefit_plan_id, status, user=None
):
    return INDIVIDUAL_SOURCE.eligible_queryset(
        custom_filters, benefit_plan_id, status, user
    )


def build_group_enrolment_queryset(custom_filters, benefit_plan_id, status, user=None):
    return GROUP_SOURCE.eligible_queryset(
        custom_filters, benefit_plan_id, status, user
    )


def _build_selection(
    *,
    source,
    assignment_model,
    assignment_field,
    custom_filters,
    benefit_plan_id,
    status,
    user=None,
    materialize_selected_ids=True,
    candidate_ids=None,
    benefit_plan=None,
    apply_percentage_limit=True,
):
    benefit_plan = benefit_plan or load_enrolment_phase(
        benefit_plan_id, status, source.phase_type
    )
    context = {}
    eligible = source.eligible_queryset(
        custom_filters, benefit_plan_id, status, user,
        benefit_plan=benefit_plan, selection_context=context,
    )
    if candidate_ids is not None:
        eligible = eligible.filter(id__in=candidate_ids)
    active_assignment = assignment_model.objects.filter(
        **{
            f"{assignment_field}_id": OuterRef("pk"),
            "benefit_plan_id": benefit_plan_id,
            "status": status,
            "is_deleted": False,
        }
    )
    eligible = eligible.annotate(_assigned_to_selected_plan=Exists(active_assignment))
    assigned = eligible.filter(_assigned_to_selected_plan=True)
    unassigned = eligible.filter(_assigned_to_selected_plan=False)
    current_count = assignment_model.objects.filter(
        benefit_plan_id=benefit_plan_id,
        status=status,
        is_deleted=False,
    ).count()
    selected, metadata = rank_and_cap_queryset(
        unassigned,
        benefit_plan,
        status,
        current_count,
        materialize_selected_ids=materialize_selected_ids,
        apply_percentage_limit=apply_percentage_limit,
    )
    return benefit_plan, eligible, assigned, selected, metadata, context


def build_individual_enrolment_selection(
    custom_filters,
    benefit_plan_id,
    status,
    user=None,
    materialize_selected_ids=True,
    candidate_ids=None,
    benefit_plan=None,
    apply_percentage_limit=True,
):
    _, eligible, assigned, selected, metadata, _ = _build_selection(
        source=INDIVIDUAL_SOURCE,
        assignment_model=Beneficiary,
        assignment_field="individual",
        custom_filters=custom_filters,
        benefit_plan_id=benefit_plan_id,
        status=status,
        user=user,
        materialize_selected_ids=materialize_selected_ids,
        candidate_ids=candidate_ids,
        benefit_plan=benefit_plan,
        apply_percentage_limit=apply_percentage_limit,
    )
    return {
        "individuals_assigned_to_selected_programme": assigned,
        "individuals_not_assigned_to_selected_programme": selected,
        "individual_query_with_filters": eligible,
        "benefit_plan_id": benefit_plan_id,
        "status": status,
        "user": user,
        **metadata,
    }


def build_group_enrolment_selection(
    custom_filters,
    benefit_plan_id,
    status,
    user=None,
    materialize_selected_ids=True,
    candidate_ids=None,
    benefit_plan=None,
    apply_percentage_limit=True,
):
    plan, eligible, assigned, selected, metadata, context = _build_selection(
        source=GROUP_SOURCE,
        assignment_model=GroupBeneficiary,
        assignment_field="group",
        custom_filters=custom_filters,
        benefit_plan_id=benefit_plan_id,
        status=status,
        user=user,
        materialize_selected_ids=materialize_selected_ids,
        candidate_ids=candidate_ids,
        benefit_plan=benefit_plan,
        apply_percentage_limit=apply_percentage_limit,
    )
    return {
        "groups_assigned_to_selected_programme": assigned,
        "groups_not_assigned_to_selected_programme": selected,
        "group_query_with_filters": eligible,
        "benefit_plan": plan,
        **context,
        "benefit_plan_id": benefit_plan_id,
        "status": status,
        "user": user,
        **metadata,
    }


def build_individual_enrolment_summary(
    custom_filters, benefit_plan_id, status, user=None, *, benefit_plan=None
):
    selection = build_individual_enrolment_selection(
        custom_filters,
        benefit_plan_id,
        status,
        user,
        materialize_selected_ids=False,
        benefit_plan=benefit_plan,
    )
    query = selection["individual_query_with_filters"]
    active_assignment = Beneficiary.objects.filter(
        individual_id=OuterRef("pk"),
        status=status,
        is_deleted=False,
    )
    active_selected_assignment = active_assignment.filter(benefit_plan_id=benefit_plan_id)
    query = query.annotate(
        _assigned_to_any_plan=Exists(active_assignment),
        _assigned_to_selected_plan=Exists(active_selected_assignment),
    )
    selected_count = query.count()
    not_assigned_count = query.filter(_assigned_to_any_plan=False).count()
    return {
        "number_of_selected_individuals": selected_count,
        "total_number_of_individuals": INDIVIDUAL_SOURCE.authorized_queryset(
            user
        ).count(),
        "number_of_individuals_not_assigned_to_programme": not_assigned_count,
        "number_of_individuals_assigned_to_programme": selected_count - not_assigned_count,
        "number_of_individuals_assigned_to_selected_programme": query.filter(
            _assigned_to_selected_plan=True
        ).count(),
        "number_of_individuals_to_upload": selection["will_enrol"],
        **_summary_metadata(selection),
    }


def build_group_enrolment_summary(
    custom_filters, benefit_plan_id, status, user=None, *, benefit_plan=None
):
    selection = build_group_enrolment_selection(
        custom_filters,
        benefit_plan_id,
        status,
        user,
        materialize_selected_ids=False,
        benefit_plan=benefit_plan,
    )
    query = selection["group_query_with_filters"]
    active_assignment = GroupBeneficiary.objects.filter(
        group_id=OuterRef("pk"),
        status=status,
        is_deleted=False,
    )
    active_selected_assignment = active_assignment.filter(benefit_plan_id=benefit_plan_id)
    query = query.annotate(
        _assigned_to_any_plan=Exists(active_assignment),
        _assigned_to_selected_plan=Exists(active_selected_assignment),
    )
    selected_count = query.count()
    not_assigned_count = query.filter(_assigned_to_any_plan=False).count()
    enrolled_count = selection["enrolled_groups"].annotate(
        _enrolled=Exists(active_selected_assignment),
    ).filter(_enrolled=True).distinct().count()
    verified_pool = query.filter(
        _assigned_to_selected_plan=False,
        **{f"json_ext__{EnrolmentConfig.registry_household_verification_field}":
           EnrolmentConfig.registry_verified_household_value},
    ).count()
    return {
        "verified_unenrolled_households": verified_pool,
        "phase_target": selection["benefit_plan"].max_beneficiaries,
        "enrolled_households": enrolled_count,
        "number_of_selected_groups": selected_count,
        "total_number_of_groups": selection["authorized_groups"].count(),
        "number_of_groups_not_assigned_to_programme": not_assigned_count,
        "number_of_groups_assigned_to_programme": selected_count - not_assigned_count,
        "number_of_groups_assigned_to_selected_programme": query.filter(
            _assigned_to_selected_plan=True
        ).count(),
        "number_of_groups_to_upload": selection["will_enrol"],
        **_summary_metadata(selection),
    }


def _summary_metadata(selection):
    return {
        "pool_size": selection["pool_size"],
        "below_minimum_score": selection["below_minimum_score"],
        "programme_profile": selection["programme_profile"],
        "quota_fill": selection["quota_fill"],
        "cap_applied": selection["cap_applied"],
        "will_enrol": selection["will_enrol"],
        "enrolment_ranking": selection["ranking"],
        "percentage": selection["percentage"],
    }


class EnrolmentService:
    def __init__(self, user):
        self.user = user

    @register_service_signal("enrolment_service.select_individuals_to_benefit_plan")
    def select_individuals_to_benefit_plan(
        self, custom_filters, benefit_plan_id, status, user=None
    ):
        from enrolment.confirmation import confirm_individual_enrolment

        acting_user = user or self.user
        return confirm_individual_enrolment(
            custom_filters, benefit_plan_id, status, acting_user
        )

    @register_service_signal("enrolment_service.select_groups_to_benefit_plan")
    def select_groups_to_benefit_plan(
        self, custom_filters, benefit_plan_id, status, user=None
    ):
        from enrolment.confirmation import confirm_group_enrolment

        acting_user = user or self.user
        return confirm_group_enrolment(
            custom_filters, benefit_plan_id, status, acting_user
        )


# American-spelling compatibility with existing callers.
build_individual_enrollment_queryset = build_individual_enrolment_queryset
build_group_enrollment_queryset = build_group_enrolment_queryset
build_individual_enrollment_selection = build_individual_enrolment_selection
build_group_enrollment_selection = build_group_enrolment_selection
build_individual_enrollment_summary = build_individual_enrolment_summary
build_group_enrollment_summary = build_group_enrolment_summary
