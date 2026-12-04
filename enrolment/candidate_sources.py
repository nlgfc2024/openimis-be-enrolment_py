from django.core.exceptions import PermissionDenied
from django.db.models import Count, Exists, OuterRef

from core.custom_filters import CustomFilterWizardStorage
from individual.data_source import benefit_plan_data_source, data_source_q
from individual.models import Group, Individual

from enrolment.criteria import load_enrolment_phase, merge_enrolment_criteria
from enrolment.district import apply_district_filters, scoped_groups
from enrolment.membership import (
    active_household_memberships,
    primary_worker_membership_filter,
    verified_individual_filter,
)
from enrolment.profiles import apply_profile_eligibility


def _require_authenticated_user(user, candidate_label):
    if user is None or user.is_anonymous:
        raise PermissionDenied(
            f"An authenticated user is required for {candidate_label} enrollment."
        )


class IndividualCandidateSource:
    phase_type = "INDIVIDUAL"

    def authorized_queryset(self, user=None):
        _require_authenticated_user(user, "individual")
        queryset = Individual.objects.filter(is_deleted=False)
        return Individual.get_queryset(queryset, user).distinct()

    def eligible_queryset(
        self, custom_filters, benefit_plan_id, status, user=None, *,
        benefit_plan=None, selection_context=None,
    ):
        _require_authenticated_user(user, "individual")
        # Row security must be applied before criteria, ranking, counting, or
        # pagination so no later operation can widen the authorized population.
        query = self.authorized_queryset(user)
        benefit_plan = benefit_plan or load_enrolment_phase(benefit_plan_id, status, self.phase_type)
        query = query.filter(
            data_source_q(benefit_plan_data_source(benefit_plan)),
            verified_individual_filter(),
        )
        filters = merge_enrolment_criteria(
            custom_filters,
            benefit_plan_id,
            status,
            self.phase_type,
            benefit_plan=benefit_plan,
        )
        active_membership = active_household_memberships().filter(
            individual_id=OuterRef("pk")
        )
        query = query.annotate(
            _has_active_household_membership=Exists(active_membership)
        ).filter(_has_active_household_membership=False)
        query = apply_profile_eligibility(query, benefit_plan, self.phase_type)
        return CustomFilterWizardStorage.build_custom_filters_queryset(
            "individual",
            "Individual",
            filters,
            query,
        ).distinct()


class GroupCandidateSource:
    phase_type = "GROUP"

    def authorized_queryset(self, user=None):
        _require_authenticated_user(user, "household")
        queryset = Group.objects.filter(is_deleted=False)
        return scoped_groups(queryset, user).distinct()

    def eligible_queryset(
        self, custom_filters, benefit_plan_id, status, user=None, *,
        benefit_plan=None, selection_context=None,
    ):
        _require_authenticated_user(user, "household")
        authorized = self.authorized_queryset(user)
        benefit_plan = benefit_plan or load_enrolment_phase(benefit_plan_id, status, self.phase_type)
        query = authorized.filter(data_source_q(benefit_plan_data_source(benefit_plan))).annotate(
            _authoritative_primary_workers=Count(
                "groupindividuals",
                filter=primary_worker_membership_filter(),
            )
        ).filter(_authoritative_primary_workers=1)
        filters = merge_enrolment_criteria(
            custom_filters,
            benefit_plan_id,
            status,
            self.phase_type,
            benefit_plan=benefit_plan,
        )
        district_scopes = {}
        query, filters = apply_district_filters(
            query, filters, user, district_scopes=district_scopes,
        )
        if selection_context is not None:
            # Existing enrolments ignore eligibility criteria, but retain row
            # security and the operator's already validated district scope.
            enrolled_scope = authorized
            for condition in custom_filters or []:
                if condition in district_scopes:
                    enrolled_scope = enrolled_scope.filter(
                        location_id__in=district_scopes[condition]
                    )
            selection_context.update(
                authorized_groups=authorized, enrolled_groups=enrolled_scope,
            )
        query = apply_profile_eligibility(query, benefit_plan, self.phase_type)
        return CustomFilterWizardStorage.build_custom_filters_queryset(
            "individual",
            "Group",
            filters,
            query,
        ).distinct()


INDIVIDUAL_SOURCE = IndividualCandidateSource()
GROUP_SOURCE = GroupCandidateSource()
