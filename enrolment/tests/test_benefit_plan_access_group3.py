from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.test import SimpleTestCase

from core.service_signals import ServiceSignalBindType
from enrolment.apps import EnrolmentConfig
from enrolment.confirmation import (
    _approval_ownership,
    _authorize_enrolment_task_completion,
    _start_approval_workflow,
)
from enrolment.signals import bind_service_signals
from tasks_management.models import Task


class EnrolmentTaskOwnershipTest(SimpleTestCase):
    databases = {"default"}

    def setUp(self):
        self.user = Mock()
        self.plan = SimpleNamespace(id="plan-id")
        self.data_upload = SimpleNamespace(
            id="upload-id",
            source_name="Enrollment candidates",
        )
        self.upload_record = SimpleNamespace(
            id="record-id",
            benefit_plan_id=self.plan.id,
            data_upload_id=self.data_upload.id,
            data_upload=self.data_upload,
            workflow="Enrollment",
            is_deleted=False,
        )

    def _task(self, **changes):
        task = SimpleNamespace(
            id="task-id",
            entity_id=self.upload_record.id,
            benefit_plan_id=self.plan.id,
            benefit_plan_is_shared=False,
            business_event=EnrolmentConfig.validation_enrollment,
            status=Task.Status.ACCEPTED,
            json_ext={
                "data_upload_id": self.data_upload.id,
                "benefit_plan_id": self.plan.id,
                "beneficiary_status": "ACTIVE",
            },
        )
        for field, value in changes.items():
            setattr(task, field, value)
        return task

    @patch("enrolment.confirmation.profile_snapshot", return_value={})
    @patch(
        "enrolment.confirmation.calculate_percentage_of_invalid_items",
        return_value=0,
    )
    @patch("enrolment.confirmation.TaskService")
    def test_task_creation_records_explicit_non_shared_plan_ownership(
        self,
        task_service,
        _percentage,
        _profile,
    ):
        task_service.return_value.create.return_value = {"success": True}

        _start_approval_workflow(
            self.user,
            self.upload_record,
            "ACTIVE",
            "event",
            "individual",
            [],
            self.plan,
        )

        task_service.assert_called_once_with(self.user)
        payload = task_service.return_value.create.call_args.args[0]
        self.assertEqual(payload["benefit_plan_id"], self.plan.id)
        self.assertNotIn("benefit_plan_is_shared", payload)

    def test_completion_authorization_is_bound_before_task_completion(self):
        with patch("enrolment.signals.bind_service_signal") as bind:
            bind_service_signals()
        bind.assert_any_call(
            "task_service.complete_task",
            _authorize_enrolment_task_completion,
            bind_type=ServiceSignalBindType.BEFORE,
        )

    @patch(
        "enrolment.confirmation.benefit_plan_access_control_enabled",
        return_value=True,
    )
    def test_revoked_checker_access_is_rejected_before_any_side_effect(self, _enabled):
        task = self._task()
        query = Mock()
        query.first.return_value = task
        with patch(
            "enrolment.confirmation.Task.objects.filter",
            return_value=query,
        ), patch(
            "enrolment.confirmation.require_benefit_plan_access",
            side_effect=PermissionDenied("assignment revoked"),
        ), patch(
            "enrolment.confirmation.BenefitPlanDataUploadRecords.objects.get"
        ) as upload_record, patch(
            "enrolment.confirmation.require_benefit_plan_upload_access"
        ) as upload_access:
            with self.assertRaisesMessage(PermissionDenied, "assignment revoked"):
                _authorize_enrolment_task_completion(
                    cls_=SimpleNamespace(user=self.user),
                    data=[({"id": task.id},), {}],
                )
        upload_record.assert_not_called()
        upload_access.assert_not_called()
        self.assertEqual(task.status, Task.Status.ACCEPTED)

    @patch(
        "enrolment.confirmation.benefit_plan_access_control_enabled",
        return_value=True,
    )
    def test_authorized_checker_uses_authoritative_task_and_upload_ownership(
        self, _enabled
    ):
        task = self._task()
        query = Mock()
        query.first.return_value = task
        with patch(
            "enrolment.confirmation.Task.objects.filter",
            return_value=query,
        ), patch(
            "enrolment.confirmation.require_benefit_plan_access"
        ) as require_access, patch(
            "enrolment.confirmation.BenefitPlanDataUploadRecords.objects.get",
            return_value=self.upload_record,
        ) as upload_record, patch(
            "enrolment.confirmation.require_benefit_plan_upload_access"
        ) as upload_access:
            _authorize_enrolment_task_completion(
                cls_=SimpleNamespace(user=self.user),
                data=[({"id": task.id},), {}],
            )
        query.first.assert_called_once()
        require_access.assert_called_once_with(self.user, self.plan.id)
        upload_record.assert_called_once_with(
            id=self.upload_record.id,
            is_deleted=False,
        )
        upload_access.assert_called_once_with(
            self.user,
            self.data_upload.id,
            self.plan.id,
        )

    @patch(
        "enrolment.confirmation.benefit_plan_access_control_enabled",
        return_value=True,
    )
    def test_manipulated_task_metadata_is_rejected_before_access_or_writes(
        self, _enabled
    ):
        task = self._task()
        task.json_ext = {**task.json_ext, "benefit_plan_id": "another-plan"}
        query = Mock()
        query.first.return_value = task
        with patch(
            "enrolment.confirmation.Task.objects.filter",
            return_value=query,
        ), patch(
            "enrolment.confirmation.require_benefit_plan_access"
        ) as require_access, patch(
            "enrolment.confirmation.BenefitPlanDataUploadRecords.objects.get"
        ) as upload_record:
            with self.assertRaisesMessage(
                ValidationError,
                "ownership does not match",
            ):
                _authorize_enrolment_task_completion(
                    cls_=SimpleNamespace(user=self.user),
                    data=[({"id": task.id},), {}],
                )
        require_access.assert_not_called()
        upload_record.assert_not_called()
        self.assertEqual(task.status, Task.Status.ACCEPTED)

    @patch(
        "enrolment.confirmation.benefit_plan_access_control_enabled",
        return_value=True,
    )
    def test_shared_unowned_and_mismatched_upload_ownership_are_rejected(
        self, _enabled
    ):
        metadata = {
            "benefit_plan_id": self.plan.id,
            "data_upload_id": self.data_upload.id,
        }
        for task in (
            {"benefit_plan_id": None, "benefit_plan_is_shared": False},
            {"benefit_plan_id": None, "benefit_plan_is_shared": True},
            {"benefit_plan_id": "another-plan", "benefit_plan_is_shared": False},
        ):
            with self.subTest(task=task), self.assertRaises(ValidationError):
                _approval_ownership(task, metadata)

        mismatched = SimpleNamespace(
            **{**vars(self.upload_record), "benefit_plan_id": "another-plan"}
        )
        with self.assertRaises(ValidationError):
            _approval_ownership(
                {
                    "benefit_plan_id": self.plan.id,
                    "benefit_plan_is_shared": False,
                },
                metadata,
                mismatched,
            )

    @patch(
        "enrolment.confirmation.benefit_plan_access_control_enabled",
        return_value=False,
    )
    def test_feature_disabled_preserves_legacy_completion_behavior(self, _enabled):
        with patch("enrolment.confirmation.Task.objects.filter") as tasks:
            _authorize_enrolment_task_completion(
                cls_=SimpleNamespace(user=self.user),
                data=[({"id": "legacy-task"},), {}],
            )
        tasks.assert_not_called()
        self.assertEqual(
            _approval_ownership(
                {"benefit_plan_id": None, "benefit_plan_is_shared": False},
                {
                    "benefit_plan_id": self.plan.id,
                    "data_upload_id": self.data_upload.id,
                },
                SimpleNamespace(
                    **{
                        **vars(self.upload_record),
                        "benefit_plan_id": "legacy-mismatch",
                    }
                ),
            ),
            (self.plan.id, self.data_upload.id),
        )
