from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.core.exceptions import PermissionDenied
from django.test import SimpleTestCase, TestCase, override_settings

from core.test_helpers import create_test_technical_user
from enrolment.confirmation import (
    confirm_group_enrolment,
    confirm_individual_enrolment,
)
from enrolment.gql_mutations import (
    ConfirmGroupEnrolmentMutation,
    ConfirmIndividualEnrolmentMutation,
)
from enrolment.persistence import EnrollmentPersistenceService
from social_protection.apps import SocialProtectionConfig
from social_protection.models import UserBenefitPlanAccess
from social_protection.tests.test_helpers import create_benefit_plan


class EnrolmentWriteAccessTest(SimpleTestCase):
    databases = {"default"}

    def setUp(self):
        self.user = Mock()
        self.user.is_anonymous = False
        self.plan = SimpleNamespace(id="inaccessible-plan", code="PLAN")

    def _denied(self):
        return patch(
            "social_protection.benefit_plan_access.can_access_benefit_plan",
            return_value=False,
        )

    def test_mutations_delegate_authorization_to_confirmation_boundary(self):
        for mutation, method in (
            (ConfirmIndividualEnrolmentMutation, "select_individuals_to_benefit_plan"),
            (ConfirmGroupEnrolmentMutation, "select_groups_to_benefit_plan"),
        ):
            with self.subTest(mutation=mutation.__name__), patch(
                "enrolment.gql_mutations.EnrolmentService"
            ) as service:
                mutation._mutate(
                    self.user,
                    custom_filters=[],
                    benefit_plan_id=self.plan.id,
                    status="ACTIVE",
                )
                getattr(service.return_value, method).assert_called_once_with(
                    [], self.plan.id, "ACTIVE", self.user
                )

    def test_direct_confirmations_authorize_loaded_plan_before_selection_or_writes(self):
        for confirmation, selection_path in (
            (
                confirm_individual_enrolment,
                "enrolment.services.build_individual_enrolment_selection",
            ),
            (
                confirm_group_enrolment,
                "enrolment.services.build_group_enrolment_selection",
            ),
        ):
            manager = Mock()
            manager.get.return_value = self.plan
            with self.subTest(confirmation=confirmation.__name__), self._denied(), patch(
                "enrolment.confirmation.BenefitPlan.objects.select_for_update",
                return_value=manager,
            ), patch(selection_path) as selection, patch(
                "enrolment.confirmation.EnrollmentPersistenceService"
            ) as persistence:
                with self.assertRaisesMessage(
                    PermissionDenied, "Benefit Plan access is required."
                ):
                    confirmation([], self.plan.id, "ACTIVE", self.user)
                manager.get.assert_called_once_with(
                    id=self.plan.id,
                )
                selection.assert_not_called()
                persistence.assert_not_called()

    def test_persistence_is_internal_without_duplicate_authorization(self):
        persistence = EnrollmentPersistenceService(self.user)
        candidates = Mock()
        candidates.iterator.return_value = iter(())
        with self._denied(), patch(
            "enrolment.persistence.bulk_create_in_batches"
        ) as bulk_create:
            persistence.persist_individuals(
                self.plan.id,
                "ACTIVE",
                candidates,
            )
            bulk_create.assert_called_once()

    def test_feature_disabled_preserves_direct_confirmation_flow(self):
        manager = Mock()
        manager.get.return_value = self.plan
        candidates = Mock()
        candidates.exists.return_value = False
        selection = {"individuals_not_assigned_to_selected_programme": candidates}
        with patch.object(
            SocialProtectionConfig,
            "enable_benefit_plan_access_control",
            False,
        ), patch(
            "enrolment.confirmation.BenefitPlan.objects.select_for_update",
            return_value=manager,
        ), patch(
            "enrolment.services.build_individual_enrolment_selection",
            return_value=selection,
        ):
            result = confirm_individual_enrolment(
                [], self.plan.id, "ACTIVE", self.user
            )
        self.assertEqual(result["confirmation"]["mode"], "noop")


@override_settings(ROW_SECURITY=False)
class EnrolmentProgrammeAssignmentMatrixTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.audit_user = create_test_technical_user(
            username="enrolment-access-audit"
        )
        cls.upg_user = create_test_technical_user(username="enrolment-upg-user")
        cls.rmep_user = create_test_technical_user(username="enrolment-rmep-user")
        cls.upg = create_benefit_plan(
            cls.audit_user.username,
            payload_override={
                "code": "UPGACCESS",
                "name": "UPG access plan",
                "type": "INDIVIDUAL",
                "beneficiary_data_schema": {"properties": {}},
                "json_ext": {"advanced_criteria": {"ACTIVE": []}},
            },
        )
        cls.rmep = create_benefit_plan(
            cls.audit_user.username,
            payload_override={
                "code": "RMEPACC",
                "name": "RMEP access plan",
                "type": "GROUP",
                "beneficiary_data_schema": {"properties": {}},
                "json_ext": {"advanced_criteria": {"ACTIVE": []}},
            },
        )
        for user, plan in (
            (cls.upg_user, cls.upg),
            (cls.rmep_user, cls.rmep),
        ):
            assignment = UserBenefitPlanAccess(user=user, benefit_plan=plan)
            assignment.save(user=cls.audit_user)

    def setUp(self):
        self.original_enabled = (
            SocialProtectionConfig.enable_benefit_plan_access_control
        )
        self.original_all_access = (
            SocialProtectionConfig.gql_benefit_plan_all_access_perms
        )
        SocialProtectionConfig.enable_benefit_plan_access_control = True
        SocialProtectionConfig.gql_benefit_plan_all_access_perms = ["160006"]

    def tearDown(self):
        SocialProtectionConfig.enable_benefit_plan_access_control = (
            self.original_enabled
        )
        SocialProtectionConfig.gql_benefit_plan_all_access_perms = (
            self.original_all_access
        )

    def _resolver_reaches_authorized_boundary(
        self, user, plan, resolver_name, downstream_path
    ):
        from enrolment.schema import Query

        info = SimpleNamespace(context=SimpleNamespace(user=user))
        with patch("enrolment.schema._check_permissions"), patch(
            downstream_path,
            side_effect=RuntimeError("authorized boundary reached"),
        ):
            with self.assertRaisesMessage(
                RuntimeError, "authorized boundary reached"
            ):
                getattr(Query(), resolver_name)(
                    info,
                    benefitPlanId=plan.id,
                    status="ACTIVE",
                    customFilters=[],
                )

    def _resolver_is_denied(self, user, plan, resolver_name, downstream_path):
        from enrolment.schema import Query

        info = SimpleNamespace(context=SimpleNamespace(user=user))
        with patch("enrolment.schema._check_permissions"), patch(
            downstream_path
        ) as downstream:
            with self.assertRaises(PermissionDenied):
                getattr(Query(), resolver_name)(
                    info,
                    benefitPlanId=plan.id,
                    status="ACTIVE",
                    customFilters=[],
                )
        downstream.assert_not_called()

    def test_upg_and_rmep_users_reach_their_assigned_programme_entry_points(self):
        cases = (
            (
                self.upg_user,
                self.upg,
                "resolve_enrolment_programme_profile",
                "enrolment.schema.programme_profile_for_phase",
            ),
            (
                self.upg_user,
                self.upg,
                "resolve_individual_enrollment_summary",
                "enrolment.schema.build_individual_enrolment_summary",
            ),
            (
                self.upg_user,
                self.upg,
                "resolve_enrolment_individual_candidate",
                "enrolment.schema.build_individual_enrolment_selection",
            ),
            (
                self.rmep_user,
                self.rmep,
                "resolve_enrolment_programme_profile",
                "enrolment.schema.programme_profile_for_phase",
            ),
            (
                self.rmep_user,
                self.rmep,
                "resolve_group_enrollment_summary",
                "enrolment.schema.build_group_enrolment_summary",
            ),
            (
                self.rmep_user,
                self.rmep,
                "resolve_enrolment_group_candidate",
                "enrolment.schema.build_group_enrolment_selection",
            ),
        )
        for user, plan, resolver, downstream in cases:
            with self.subTest(user=user.username, resolver=resolver):
                self._resolver_reaches_authorized_boundary(
                    user, plan, resolver, downstream
                )

    def test_upg_and_rmep_users_are_denied_cross_programme_entry_points(self):
        cases = (
            (
                self.upg_user,
                self.rmep,
                "resolve_enrolment_programme_profile",
                "enrolment.schema.programme_profile_for_phase",
            ),
            (
                self.upg_user,
                self.rmep,
                "resolve_group_enrollment_summary",
                "enrolment.schema.build_group_enrolment_summary",
            ),
            (
                self.upg_user,
                self.rmep,
                "resolve_enrolment_group_candidate",
                "enrolment.schema.build_group_enrolment_selection",
            ),
            (
                self.rmep_user,
                self.upg,
                "resolve_enrolment_programme_profile",
                "enrolment.schema.programme_profile_for_phase",
            ),
            (
                self.rmep_user,
                self.upg,
                "resolve_individual_enrollment_summary",
                "enrolment.schema.build_individual_enrolment_summary",
            ),
            (
                self.rmep_user,
                self.upg,
                "resolve_enrolment_individual_candidate",
                "enrolment.schema.build_individual_enrolment_selection",
            ),
        )
        for user, plan, resolver, downstream in cases:
            with self.subTest(user=user.username, resolver=resolver):
                self._resolver_is_denied(user, plan, resolver, downstream)

    def test_confirmation_assignment_matrix_has_no_cross_programme_writes(self):
        cases = (
            (
                self.upg_user,
                self.upg,
                confirm_individual_enrolment,
                "enrolment.services.build_individual_enrolment_selection",
            ),
            (
                self.rmep_user,
                self.rmep,
                confirm_group_enrolment,
                "enrolment.services.build_group_enrolment_selection",
            ),
        )
        for user, plan, confirmation, selection_path in cases:
            candidates = Mock()
            candidates.exists.return_value = False
            selection_key = (
                "individuals_not_assigned_to_selected_programme"
                if plan.type == "INDIVIDUAL"
                else "groups_not_assigned_to_selected_programme"
            )
            with self.subTest(user=user.username, plan=plan.code), patch(
                selection_path, return_value={selection_key: candidates}
            ):
                result = confirmation([], plan.id, "ACTIVE", user)
                self.assertEqual(result["confirmation"]["mode"], "noop")

        for user, plan, confirmation, selection_path in (
            (
                self.upg_user,
                self.rmep,
                confirm_group_enrolment,
                "enrolment.services.build_group_enrolment_selection",
            ),
            (
                self.rmep_user,
                self.upg,
                confirm_individual_enrolment,
                "enrolment.services.build_individual_enrolment_selection",
            ),
        ):
            with self.subTest(user=user.username, plan=plan.code), patch(
                selection_path
            ) as selection, patch(
                "enrolment.confirmation.EnrollmentPersistenceService"
            ) as persistence:
                with self.assertRaises(PermissionDenied):
                    confirmation([], plan.id, "ACTIVE", user)
                selection.assert_not_called()
                persistence.assert_not_called()
