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
