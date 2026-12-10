from datetime import date, timedelta
from decimal import Decimal
import importlib
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from rest_framework.test import APIClient

from encounters.models import ScreeningEncounter
from organizations.models import Organization, PartnerNotification
from users.models import UserOrganization, UserSecurityProfile
from patients.models import Patient
from referrals.models import HospitalReferral

from .models import (
    AllocationRule, EncounterFinancialRecord, PartnerContract, PricingRule,
    OrganizationWallet, WalletLedgerEntry, WalletReservation,
    BankTransferFundingRequest,
    ServiceAllowance, ServiceAllowanceReservation,
    SettlementBatch, SettlementItem, EncounterAllocation,
    FinanceActionRequest, FinanceControlAudit,
    BillingProfile,
)
from .documents import build_bank_transfer_document_story, render_bank_transfer_document
from .services import (
    price_encounter, top_up_wallet, reserve_wallet_funds,
    capture_wallet_reservation, release_wallet_reservation,
    infer_financial_identity, earn_financial_record_allocations,
    capture_finance_for_hospital_publication,
    submit_bank_transfer_proof, verify_bank_transfer, approve_bank_transfer,
    approve_service_allowance, reserve_service_allowance, fund_allowance_reservation,
    create_settlement_batch, approve_settlement_batch, mark_settlement_batch_paid,
    cancel_settlement_batch,
    create_finance_action_request, approve_finance_action_request,
    reject_finance_action_request, reconcile_finance_controls,
    prefund_wallet_from_sentinel_treasury,
)


class FinanceEngineTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(
            clinic_id="HOSP-001",
            name="Test Hospital",
            organization_type="hospital",
        )
        self.patient = Patient.objects.create(
            patient_id="PAT-FIN-001",
            first_name="Test",
            last_name="Patient",
            date_of_birth=date(1980, 1, 1),
            sex="female",
        )
        self.encounter = ScreeningEncounter.objects.create(
            encounter_id="ENC-FIN-001",
            patient=self.patient,
            encounter_date=timezone.localdate(),
            originating_organization=self.organization,
            source_type="hospital_referral",
            workflow_route="sentinel_managed",
            payment_responsibility="hospital",
        )
        self.contract = PartnerContract.objects.create(
            organization=self.organization,
            name="Hospital Programme",
            programme="diabetic_screening",
            status=PartnerContract.Status.ACTIVE,
            effective_from=date(2026, 1, 1),
        )
        self.rule = PricingRule.objects.create(
            contract=self.contract,
            name="Hospital Standard",
            service_type="retinal_assessment",
            source_type="hospital_referral",
            gross_amount=Decimal("15000.00"),
            effective_from=date(2026, 1, 1),
        )
        AllocationRule.objects.create(
            pricing_rule=self.rule,
            beneficiary_role=AllocationRule.BeneficiaryRole.HOSPITAL,
            calculation_type=AllocationRule.CalculationType.FIXED,
            fixed_amount=Decimal("2500.00"),
        )
        AllocationRule.objects.create(
            pricing_rule=self.rule,
            beneficiary_role=AllocationRule.BeneficiaryRole.CLINIC,
            calculation_type=AllocationRule.CalculationType.FIXED,
            fixed_amount=Decimal("7500.00"),
        )
        AllocationRule.objects.create(
            pricing_rule=self.rule,
            beneficiary_role=AllocationRule.BeneficiaryRole.SENTINEL,
            calculation_type=AllocationRule.CalculationType.FIXED,
            fixed_amount=Decimal("5000.00"),
        )

    def test_financial_record_is_created_with_encounter(self):
        self.assertTrue(EncounterFinancialRecord.objects.filter(encounter=self.encounter).exists())

    def test_encounter_prices_and_allocates_exactly(self):
        record = price_encounter(self.encounter)
        self.assertEqual(record.gross_amount, Decimal("15000.00"))
        self.assertEqual(record.allocated_amount, Decimal("15000.00"))
        self.assertEqual(record.allocations.count(), 3)
        self.assertEqual(record.status, EncounterFinancialRecord.Status.AWAITING_PAYMENT)
        self.assertEqual(record.service_pathway, EncounterFinancialRecord.ServicePathway.HOSPITAL_REFERRED)
        self.assertEqual(record.payer_type, EncounterFinancialRecord.PayerType.ORGANIZATION)
        self.assertEqual(record.payment_method, EncounterFinancialRecord.PaymentMethod.WALLET)
        self.assertTrue(
            all(
                allocation.status == allocation.Status.PENDING_SERVICE
                for allocation in record.allocations.all()
            )
        )

    def test_patient_payment_identity_is_independent_from_pathway(self):
        self.encounter.payment_responsibility = "patient"
        self.encounter.save(update_fields=["payment_responsibility"])
        pathway, payer, collector, method = infer_financial_identity(self.encounter)
        self.assertEqual(pathway, EncounterFinancialRecord.ServicePathway.HOSPITAL_REFERRED)
        self.assertEqual(payer, EncounterFinancialRecord.PayerType.PATIENT)
        self.assertEqual(collector, EncounterFinancialRecord.CollectorType.HOSPITAL)
        self.assertEqual(method, EncounterFinancialRecord.PaymentMethod.PAYSTACK)

    def test_dynamic_hospital_and_testing_clinic_beneficiaries_are_frozen(self):
        clinic = Organization.objects.create(
            clinic_id="CLINIC-001",
            name="Testing Clinic",
            organization_type="clinic",
        )
        referral = HospitalReferral.objects.create(
            source_hospital=self.organization,
            matched_clinic=clinic,
            patient=self.patient,
            first_name=self.patient.first_name,
            last_name=self.patient.last_name,
            reason_for_referral="Retinal assessment",
        )
        self.encounter.hospital_referral = referral
        self.encounter.originating_organization = clinic
        self.encounter.save(update_fields=["hospital_referral", "originating_organization"])

        dynamic_rule = PricingRule.objects.create(
            contract=self.contract,
            name="Dynamic multi-party allocation",
            service_type="retinal_assessment",
            source_type="hospital_referral",
            gross_amount=Decimal("15000.00"),
            effective_from=date(2026, 1, 1),
            priority=1,
        )
        AllocationRule.objects.create(
            pricing_rule=dynamic_rule,
            beneficiary_role=AllocationRule.BeneficiaryRole.HOSPITAL,
            beneficiary_source=AllocationRule.BeneficiarySource.REFERRING_HOSPITAL,
            calculation_type=AllocationRule.CalculationType.FIXED,
            fixed_amount=Decimal("2500.00"),
        )
        AllocationRule.objects.create(
            pricing_rule=dynamic_rule,
            beneficiary_role=AllocationRule.BeneficiaryRole.CLINIC,
            beneficiary_source=AllocationRule.BeneficiarySource.TESTING_CLINIC,
            calculation_type=AllocationRule.CalculationType.FIXED,
            fixed_amount=Decimal("7500.00"),
        )
        AllocationRule.objects.create(
            pricing_rule=dynamic_rule,
            beneficiary_role=AllocationRule.BeneficiaryRole.SENTINEL,
            calculation_type=AllocationRule.CalculationType.FIXED,
            fixed_amount=Decimal("5000.00"),
        )

        record = price_encounter(self.encounter)
        hospital_allocation = record.allocations.get(
            beneficiary_role=AllocationRule.BeneficiaryRole.HOSPITAL
        )
        clinic_allocation = record.allocations.get(
            beneficiary_role=AllocationRule.BeneficiaryRole.CLINIC
        )
        self.assertEqual(hospital_allocation.beneficiary_organization, self.organization)
        self.assertEqual(clinic_allocation.beneficiary_organization, clinic)
        self.assertEqual(
            hospital_allocation.rule_snapshot["beneficiary_organization_id"], self.organization.id
        )

    def test_invalid_allocation_total_is_rejected(self):
        invalid_rule = PricingRule.objects.create(
            contract=self.contract,
            name="Invalid Hospital Pricing",
            service_type="retinal_assessment",
            source_type="hospital_referral",
            gross_amount=Decimal("15000.00"),
            effective_from=date(2026, 1, 1),
            priority=100,
        )

        AllocationRule.objects.create(
            pricing_rule=invalid_rule,
            beneficiary_role=AllocationRule.BeneficiaryRole.HOSPITAL,
            calculation_type=AllocationRule.CalculationType.FIXED,
            fixed_amount=Decimal("2500.00"),
        )

        AllocationRule.objects.create(
            pricing_rule=invalid_rule,
            beneficiary_role=AllocationRule.BeneficiaryRole.CLINIC,
            calculation_type=AllocationRule.CalculationType.FIXED,
            fixed_amount=Decimal("7500.00"),
        )

        # Total allocation is only ₦10,000 instead of ₦15,000.
        # This should be rejected by the pricing engine.
        with self.assertRaises(ValidationError):
            price_encounter(self.encounter)


class WalletEngineTests(FinanceEngineTests):
    def setUp(self):
        super().setUp()
        self.record = price_encounter(self.encounter)
        self.wallet = OrganizationWallet.objects.create(
            organization=self.organization,
            currency="NGN",
            credit_limit=Decimal("0.00"),
        )

    def test_top_up_is_idempotent(self):
        first = top_up_wallet(self.wallet, Decimal("20000.00"), "topup-001")
        second = top_up_wallet(self.wallet, Decimal("20000.00"), "topup-001")
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(self.wallet.available_balance, Decimal("20000.00"))
        self.assertEqual(WalletLedgerEntry.objects.count(), 1)

    def test_reserve_moves_available_to_reserved(self):
        top_up_wallet(self.wallet, Decimal("15000.00"), "topup-002")
        reservation = reserve_wallet_funds(
            self.wallet,
            self.record,
            Decimal("15000.00"),
            "reserve-001",
        )
        self.assertEqual(reservation.status, WalletReservation.Status.ACTIVE)
        self.assertEqual(self.wallet.available_balance, Decimal("0.00"))
        self.assertEqual(self.wallet.reserved_balance, Decimal("15000.00"))
        self.record.refresh_from_db()
        self.assertEqual(self.record.status, EncounterFinancialRecord.Status.WALLET_RESERVED)

    def test_capture_consumes_reserved_funds_and_releases_report(self):
        top_up_wallet(self.wallet, Decimal("15000.00"), "topup-003")
        reservation = reserve_wallet_funds(
            self.wallet,
            self.record,
            Decimal("15000.00"),
            "reserve-002",
        )
        capture_wallet_reservation(reservation, idempotency_key="capture-001")
        reservation.refresh_from_db()
        self.record.refresh_from_db()
        self.assertEqual(reservation.status, WalletReservation.Status.CAPTURED)
        self.assertEqual(self.wallet.available_balance, Decimal("0.00"))
        self.assertEqual(self.wallet.reserved_balance, Decimal("0.00"))
        self.assertEqual(self.record.outstanding_amount, Decimal("0.00"))
        self.assertTrue(self.record.financially_releasable)
        self.assertEqual(self.record.status, EncounterFinancialRecord.Status.CAPTURED)

    def test_allocation_earning_is_explicit_and_idempotent(self):
        top_up_wallet(self.wallet, Decimal("15000.00"), "topup-earn")
        reservation = reserve_wallet_funds(
            self.wallet, self.record, Decimal("15000.00"), "reserve-earn"
        )
        capture_wallet_reservation(reservation, idempotency_key="capture-earn")
        self.assertFalse(
            self.record.allocations.filter(
                status=self.record.allocations.model.Status.EARNED
            ).exists()
        )
        earn_financial_record_allocations(self.record)
        earn_financial_record_allocations(self.record)
        self.assertEqual(
            self.record.allocations.filter(
                status=self.record.allocations.model.Status.EARNED
            ).count(),
            3,
        )
        self.assertEqual(
            self.record.audit_entries.filter(action="allocations_earned").count(), 1
        )

    def test_treasury_prefunding_returns_only_captured_prefunded_value(self):
        treasury_org = Organization.objects.create(
            clinic_id="TREASURY-PREFUND-001",
            name="Project Sentinel Treasury Test",
            organization_type="sentinel",
            is_sentinel_treasury=True,
        )
        treasury = OrganizationWallet.objects.create(
            organization=treasury_org, currency="NGN", credit_limit=Decimal("0.00")
        )
        top_up_wallet(treasury, Decimal("50000.00"), "treasury-prefund-seed")

        first = prefund_wallet_from_sentinel_treasury(
            treasury_wallet=treasury, target_wallet=self.wallet, amount=Decimal("15000.00"),
            idempotency_key="prefund-test-001", reference="TEST-PREFUND",
        )
        second = prefund_wallet_from_sentinel_treasury(
            treasury_wallet=treasury, target_wallet=self.wallet, amount=Decimal("15000.00"),
            idempotency_key="prefund-test-001", reference="TEST-PREFUND",
        )
        self.assertEqual(first[0].pk, second[0].pk)
        self.assertEqual(first[1].pk, second[1].pk)
        from finance.services import create_finance_action_request

        with self.assertRaisesMessage(ValidationError, "controlled Treasury reversal"):
            create_finance_action_request(
                action_type=FinanceActionRequest.ActionType.REVERSAL, wallet=self.wallet,
                amount=Decimal("15000.00"), reason="Synthetic prefunding correction",
                external_reference="TEST-PREFUND-REVERSAL", idempotency_key="prefund-generic-reversal",
                requested_by=None, related_entry=first[1],
            )
        with self.assertRaises(ValidationError):
            prefund_wallet_from_sentinel_treasury(
                treasury_wallet=treasury, target_wallet=self.wallet, amount=Decimal("16000.00"),
                idempotency_key="prefund-test-001", reference="MISMATCHED-PREFUND",
            )
        self.assertEqual(treasury.available_balance, Decimal("35000.00"))
        self.assertEqual(self.wallet.available_balance, Decimal("15000.00"))

        reservation = reserve_wallet_funds(
            self.wallet, self.record, Decimal("15000.00"), "prefund-reserve-001"
        )
        capture_wallet_reservation(reservation, idempotency_key="prefund-capture-001")
        treasury.refresh_from_db()
        self.wallet.refresh_from_db()
        self.assertEqual(treasury.available_balance, Decimal("50000.00"))
        self.assertEqual(self.wallet.available_balance, Decimal("0.00"))
        self.assertEqual(self.wallet.reserved_balance, Decimal("0.00"))
        self.assertEqual(
            WalletLedgerEntry.objects.filter(
                wallet=treasury, metadata__direction="captured_prefunding_return"
            ).count(), 1
        )

    def test_controlled_unused_prefunding_returns_preserve_external_funds(self):
        from django.db import IntegrityError, transaction
        from finance.services import approve_finance_action_request, create_finance_action_request

        roles = {}
        for role in ("operator", "approver"):
            actor = get_user_model().objects.create_user(username=f"prefunding-{role}")
            actor.groups.add(Group.objects.get_or_create(name=f"finance_{role}")[0])
            UserSecurityProfile.objects.update_or_create(user=actor, defaults={"is_internal_sentinel_staff": True})
            roles[role] = actor
        treasury_org = Organization.objects.create(
            clinic_id="TREASURY-RETURN-TEST", name="Synthetic Treasury", organization_type="sentinel",
            is_sentinel_treasury=True,
        )
        treasury = OrganizationWallet.objects.create(organization=treasury_org, currency="NGN")
        top_up_wallet(treasury, Decimal("777140.00"), "return-treasury-seed")
        top_up_wallet(self.wallet, Decimal("140.00"), "return-external-seed")
        second = ScreeningEncounter.objects.create(
            encounter_id="ENC-SECOND-PREFUND-CAPTURE", patient=self.encounter.patient,
            encounter_date=self.encounter.encounter_date, originating_organization=self.organization,
            source_type="hospital_referral", workflow_route="sentinel_managed", payment_responsibility="hospital",
        )
        second_record = price_encounter(second)
        _, credit = prefund_wallet_from_sentinel_treasury(
            treasury_wallet=treasury, target_wallet=self.wallet,
            amount=Decimal("500000.00"), idempotency_key="return-first-pool",
        )
        def request(amount, key):
            return create_finance_action_request(
                wallet=self.wallet, related_entry=credit, action_type=FinanceActionRequest.ActionType.PREFUNDING_RETURN,
                amount=amount, reason="Return unused synthetic Treasury prefunding", external_reference=key,
                idempotency_key=key, requested_by=roles["operator"],
            )

        for index, record in enumerate([self.record, second_record]):
            reserved = reserve_wallet_funds(self.wallet, record, Decimal("12500.00"), f"return-reserve-{index}")
            with self.assertRaisesMessage(ValidationError, "Close outstanding reservations"):
                request(Decimal("475000.00"), f"return-blocked-{index}")
            capture_wallet_reservation(reserved, idempotency_key=f"return-capture-{index}")

        with self.assertRaisesMessage(ValidationError, "exceeds verified unused"):
            request(Decimal("475000.01"), "return-too-large")
        client = APIClient()
        client.force_authenticate(roles["operator"])
        pools = client.get("/api/finance/action-requests/prefunding-pools/")
        self.assertEqual(pools.status_code, 200)
        self.assertEqual(pools.data[0]["available"], "475000.00")
        action = request(Decimal("475000.00"), "return-remaining")
        self.assertEqual(request(Decimal("475000.00"), "return-remaining").pk, action.pk)
        with self.assertRaises(IntegrityError), transaction.atomic():
            FinanceActionRequest.objects.filter(pk=action.pk).update(status=FinanceActionRequest.Status.APPROVED)
        self.assertEqual(self.wallet.available_balance, Decimal("475140.00"))
        roles["operator"].groups.add(Group.objects.get(name="finance_approver"))
        with self.assertRaisesMessage(ValidationError, "requester cannot approve"):
            approve_finance_action_request(action, decided_by=roles["operator"])
        posted = approve_finance_action_request(action, decided_by=roles["approver"])
        self.assertEqual(approve_finance_action_request(action, decided_by=roles["approver"]).posted_entry_id, posted.posted_entry_id)
        self.assertEqual(self.wallet.available_balance, Decimal("140.00"))
        self.assertEqual(treasury.available_balance, Decimal("777140.00"))
        with self.assertRaisesMessage(ValidationError, "exceeds verified unused"):
            request(Decimal("0.01"), "return-exhausted-pool")
        _, fresh = prefund_wallet_from_sentinel_treasury(
            treasury_wallet=treasury, target_wallet=self.wallet,
            amount=Decimal("500000.00"), idempotency_key="return-new-pool",
        )
        self.assertEqual(self.wallet.available_balance + treasury.available_balance, Decimal("777280.00"))
        from finance.prefunding import remaining_prefunding

        self.assertEqual(remaining_prefunding(credit), Decimal("0.00"))
        self.assertEqual(remaining_prefunding(fresh), Decimal("500000.00"))
        WalletLedgerEntry.objects.create(
            wallet=self.wallet, currency="NGN", entry_type=WalletLedgerEntry.EntryType.ADJUSTMENT,
            available_delta=Decimal("-5.00"), idempotency_key="return-unattributed-adjustment",
        )
        from finance.services import reconcile_finance_controls

        issues = reconcile_finance_controls()["issues"]
        self.assertIn({
            "code": "PREFUNDING_OWNERSHIP_UNVERIFIED", "wallet_id": self.wallet.pk,
            "prefunding_credit_entry_id": fresh.pk,
        }, issues)
        with self.assertRaisesMessage(ValidationError, "ownership cannot be verified"):
            create_finance_action_request(
                wallet=self.wallet, related_entry=fresh, action_type=FinanceActionRequest.ActionType.PREFUNDING_RETURN,
                amount=Decimal("1.00"), reason="Blocked synthetic return", external_reference="unknown-source",
                idempotency_key="return-blocked-unknown-source", requested_by=roles["operator"],
            )

    def test_ordinary_wallet_capture_is_not_swept_to_treasury(self):
        treasury_org = Organization.objects.create(
            clinic_id="TREASURY-ORDINARY-001",
            name="Project Sentinel Treasury Ordinary Test",
            organization_type="sentinel",
            is_sentinel_treasury=True,
        )
        treasury = OrganizationWallet.objects.create(
            organization=treasury_org, currency="NGN", credit_limit=Decimal("0.00")
        )
        top_up_wallet(treasury, Decimal("50000.00"), "treasury-ordinary-seed")
        top_up_wallet(self.wallet, Decimal("15000.00"), "ordinary-clinic-funding")
        reservation = reserve_wallet_funds(
            self.wallet, self.record, Decimal("15000.00"), "ordinary-reserve-001"
        )
        capture_wallet_reservation(reservation, idempotency_key="ordinary-capture-001")
        treasury.refresh_from_db()
        self.assertEqual(treasury.available_balance, Decimal("50000.00"))
        self.assertFalse(
            WalletLedgerEntry.objects.filter(
                wallet=treasury, metadata__direction="captured_prefunding_return"
            ).exists()
        )

    def test_release_returns_reserved_funds(self):
        top_up_wallet(self.wallet, Decimal("15000.00"), "topup-004")
        reservation = reserve_wallet_funds(
            self.wallet,
            self.record,
            Decimal("15000.00"),
            "reserve-003",
        )
        release_wallet_reservation(reservation, idempotency_key="release-001")
        reservation.refresh_from_db()
        self.record.refresh_from_db()
        self.assertEqual(reservation.status, WalletReservation.Status.RELEASED)
        self.assertEqual(self.wallet.available_balance, Decimal("15000.00"))
        self.assertEqual(self.wallet.reserved_balance, Decimal("0.00"))
        self.assertEqual(self.record.status, EncounterFinancialRecord.Status.AWAITING_PAYMENT)

    def test_insufficient_funds_are_rejected(self):
        with self.assertRaises(ValidationError):
            reserve_wallet_funds(
                self.wallet,
                self.record,
                Decimal("15000.00"),
                "reserve-004",
            )

    def test_ledger_entries_are_immutable(self):
        entry = top_up_wallet(self.wallet, Decimal("1000.00"), "topup-005")
        entry.description = "Changed"
        with self.assertRaises(ValidationError):
            entry.save()
        with self.assertRaises(ValidationError):
            entry.delete()


class NegotiatedPricingAndAutomationTests(WalletEngineTests):
    def test_clinic_direct_completion_captures_and_earns_once(self):
        top_up_wallet(self.wallet, Decimal("15000.00"), "clinic-trigger-topup")
        from .services import reserve_financial_record_from_originating_wallet
        reserve_financial_record_from_originating_wallet(self.record)
        self.record.service_pathway = EncounterFinancialRecord.ServicePathway.CLINIC_DIRECT
        self.record.save(update_fields=["service_pathway", "updated_at"])
        self.encounter.source_type = "clinic_direct"
        self.encounter.screening_status = "completed"
        self.encounter.save(update_fields=["source_type", "screening_status", "updated_at"])

        self.record.refresh_from_db()
        self.assertEqual(self.record.status, EncounterFinancialRecord.Status.CAPTURED)
        self.assertTrue(self.record.financially_releasable)
        self.assertEqual(
            self.record.allocations.filter(status=self.record.allocations.model.Status.EARNED).count(),
            3,
        )

    def test_hospital_completion_does_not_capture_reserved_funds(self):
        top_up_wallet(self.wallet, Decimal("15000.00"), "hospital-trigger-topup")
        from .services import reserve_financial_record_from_originating_wallet
        reserve_financial_record_from_originating_wallet(self.record)

        self.encounter.screening_status = "completed"
        self.encounter.save(update_fields=["screening_status", "updated_at"])

        self.record.refresh_from_db()
        self.assertEqual(self.record.status, EncounterFinancialRecord.Status.WALLET_RESERVED)
        self.assertFalse(self.record.financially_releasable)
        self.assertFalse(
            self.record.allocations.filter(status=self.record.allocations.model.Status.EARNED).exists()
        )

    def test_hospital_publication_capture_is_idempotent_and_earns_once(self):
        top_up_wallet(self.wallet, Decimal("15000.00"), "hospital-publication-topup")
        from .services import reserve_financial_record_from_originating_wallet
        reserve_financial_record_from_originating_wallet(self.record)

        capture_finance_for_hospital_publication(self.encounter)
        capture_finance_for_hospital_publication(self.encounter)

        self.record.refresh_from_db()
        self.assertEqual(self.record.status, EncounterFinancialRecord.Status.CAPTURED)
        self.assertTrue(self.record.financially_releasable)
        self.assertEqual(
            self.record.allocations.filter(status=self.record.allocations.model.Status.EARNED).count(),
            3,
        )
        self.assertEqual(
            self.record.wallet_ledger_entries.filter(
                entry_type=WalletLedgerEntry.EntryType.SERVICE_CAPTURE
            ).count(),
            1,
        )

    def test_hospital_publication_requires_covered_finance(self):
        with self.assertRaisesMessage(ValidationError, "PAYMENT_REQUIRED"):
            capture_finance_for_hospital_publication(self.encounter)

    def test_approved_credit_does_not_publish_or_earn_before_funding(self):
        self.contract.credit_allowed = True
        self.contract.save(update_fields=["credit_allowed", "updated_at"])
        self.record.service_pathway = EncounterFinancialRecord.ServicePathway.CLINIC_DIRECT
        self.record.save(update_fields=["service_pathway", "updated_at"])
        self.encounter.source_type = "clinic_direct"
        self.encounter.screening_status = "completed"
        self.encounter.save(update_fields=["source_type", "screening_status", "updated_at"])

        self.record.refresh_from_db()
        self.assertEqual(self.record.status, EncounterFinancialRecord.Status.APPROVED_CREDIT)
        self.assertFalse(self.record.financially_releasable)
        self.assertFalse(
            self.record.allocations.filter(status=self.record.allocations.model.Status.EARNED).exists()
        )

    def test_negotiated_price_is_reserved_not_global_default(self):
        negotiated_rule = PricingRule.objects.create(
            contract=self.contract,
            name="Negotiated Hospital Rate",
            service_type="retinal_assessment",
            source_type="hospital_referral",
            gross_amount=Decimal("12500.00"),
            effective_from=date(2026, 1, 1),
            priority=1,
        )
        AllocationRule.objects.create(
            pricing_rule=negotiated_rule,
            beneficiary_role=AllocationRule.BeneficiaryRole.SENTINEL,
            calculation_type=AllocationRule.CalculationType.FIXED,
            fixed_amount=Decimal("12500.00"),
        )
        self.record = price_encounter(self.encounter, force=True)
        top_up_wallet(self.wallet, Decimal("20000.00"), "negotiated-topup")
        from .services import reserve_financial_record_from_originating_wallet
        reservation = reserve_financial_record_from_originating_wallet(self.record)
        self.assertEqual(reservation.amount, Decimal("12500.00"))
        self.assertEqual(self.wallet.available_balance, Decimal("7500.00"))

    def test_automatic_capture_uses_existing_reservation(self):
        top_up_wallet(self.wallet, Decimal("15000.00"), "automation-topup")
        from .services import (
            reserve_financial_record_from_originating_wallet,
            capture_financial_record_wallet_reservation,
        )
        reserve_financial_record_from_originating_wallet(self.record)
        capture_financial_record_wallet_reservation(self.record)
        self.record.refresh_from_db()
        self.assertEqual(self.record.status, EncounterFinancialRecord.Status.CAPTURED)
        self.assertEqual(self.record.outstanding_amount, Decimal("0.00"))


class BankTransferFundingTests(WalletEngineTests):
    def setUp(self):
        super().setUp()
        self.user = get_user_model().objects.create_user(username="finance-verifier")
        self.approver = get_user_model().objects.create_user(username="finance-approver")
        self.partner_user = get_user_model().objects.create_user(username="hospital-finance-user")
        UserOrganization.objects.create(user=self.partner_user, organization=self.organization)
        self.request = BankTransferFundingRequest.objects.create(
            wallet=self.wallet,
            requested_amount=Decimal("50000.00"),
            currency="NGN",
            requester=self.user,
            expires_at=timezone.now() + timedelta(days=7),
            billing_snapshot={
                "legal_entity_name": "Snapshot Legal Entity", "trading_name": "Sentinel",
                "registered_address": "10 Finance Avenue", "company_registration_number": "RC-123",
                "finance_email": "finance@example.test", "finance_phone": "+234 000 0000",
                "bank_name": "Test Bank", "bank_account_name": "Snapshot Legal Entity",
                "bank_account_number": "0000000000", "bank_branch_code": "001",
                "transfer_instructions": "Use the exact funding reference.",
                "receipt_prefix": "SEN-RCPT",
            },
            customer_snapshot={"name": "Test Hospital", "address": "20 Partner Road"},
        )

    def _story_text(self, receipt=False):
        _, story = build_bank_transfer_document_story(self.request, receipt=receipt)
        values = []

        def collect(item):
            if hasattr(item, "getPlainText"):
                values.append(item.getPlainText())
            for row in getattr(item, "_cellvalues", []):
                for cell in row:
                    if isinstance(cell, (list, tuple)):
                        for child in cell:
                            collect(child)
                    else:
                        collect(cell)

        for flowable in story:
            collect(flowable)
        return " ".join(values)

    def _submit_and_verify(self, amount="50000.00", reference="BANK-TXN-001"):
        proof = SimpleUploadedFile("receipt.pdf", b"test receipt", content_type="application/pdf")
        submit_bank_transfer_proof(self.request, proof, actor=self.user)
        return verify_bank_transfer(
            self.request,
            received_amount=Decimal(amount),
            bank_transaction_reference=reference,
            value_date=timezone.localdate(),
            actor=self.user,
        )

    def test_proof_does_not_credit_wallet(self):
        proof = SimpleUploadedFile("receipt.pdf", b"test receipt", content_type="application/pdf")
        request = submit_bank_transfer_proof(self.request, proof, actor=self.user)
        self.assertEqual(request.status, BankTransferFundingRequest.Status.PROOF_SUBMITTED)
        self.assertEqual(self.wallet.available_balance, Decimal("0.00"))
        self.assertEqual(WalletLedgerEntry.objects.count(), 0)

    def test_verified_transfer_credits_actual_amount_once_on_approval(self):
        request = self._submit_and_verify()
        self.assertEqual(request.status, BankTransferFundingRequest.Status.VERIFIED)
        self.assertEqual(self.wallet.available_balance, Decimal("0.00"))
        first = approve_bank_transfer(request, actor=self.approver)
        second = approve_bank_transfer(request, actor=self.approver)
        self.assertEqual(first.ledger_entry_id, second.ledger_entry_id)
        self.assertEqual(self.wallet.available_balance, Decimal("50000.00"))
        self.assertEqual(WalletLedgerEntry.objects.count(), 1)
        self.assertEqual(
            PartnerNotification.objects.filter(
                recipient=self.partner_user,
                notification_type="wallet_credited",
            ).count(),
            1,
        )

    def test_underpayment_is_flagged_and_credits_only_received_amount(self):
        request = self._submit_and_verify(amount="45000.00")
        self.assertEqual(request.status, BankTransferFundingRequest.Status.UNDERPAID)
        approve_bank_transfer(request, actor=self.approver)
        self.assertEqual(self.wallet.available_balance, Decimal("45000.00"))

    def test_verifier_cannot_approve_same_transfer(self):
        request = self._submit_and_verify()
        with self.assertRaisesMessage(ValidationError, "Maker-checker"):
            approve_bank_transfer(request, actor=self.user)
        self.assertEqual(self.wallet.available_balance, Decimal("0.00"))

    def test_duplicate_bank_transaction_reference_is_rejected(self):
        self._submit_and_verify(reference="DUPLICATE-REF")
        other = BankTransferFundingRequest.objects.create(
            wallet=self.wallet,
            requested_amount=Decimal("10000.00"),
            currency="NGN",
        )
        proof = SimpleUploadedFile("other.pdf", b"other receipt", content_type="application/pdf")
        submit_bank_transfer_proof(other, proof, actor=self.user)
        with self.assertRaisesMessage(ValidationError, "already been used"):
            verify_bank_transfer(
                other,
                received_amount=Decimal("10000.00"),
                bank_transaction_reference="DUPLICATE-REF",
                value_date=timezone.localdate(),
                actor=self.user,
            )

    def test_expired_request_rejects_proof_and_does_not_credit(self):
        self.request.expires_at = timezone.now() - timedelta(minutes=1)
        self.request.save(update_fields=["expires_at", "updated_at"])
        proof = SimpleUploadedFile("late.pdf", b"late receipt", content_type="application/pdf")
        with self.assertRaisesMessage(ValidationError, "expired"):
            submit_bank_transfer_proof(self.request, proof, actor=self.user)
        self.request.refresh_from_db()
        self.assertEqual(self.wallet.available_balance, Decimal("0.00"))

    def test_funding_request_and_credited_receipt_render_as_pdfs(self):
        self.request.billing_snapshot = {
            "legal_entity_name": "Afriophthalmics", "trading_name": "Sentinel",
            "bank_name": "Test Bank", "bank_account_name": "Afriophthalmics",
            "bank_account_number": "0000000000", "currency": "NGN",
            "receipt_prefix": "SEN-RCPT",
        }
        self.request.customer_snapshot = {"name": "Test Hospital", "address": "Test address"}
        self.request.save(update_fields=["billing_snapshot", "customer_snapshot", "updated_at"])
        self.assertTrue(render_bank_transfer_document(self.request).startswith(b"%PDF"))
        request = self._submit_and_verify()
        request = approve_bank_transfer(request, actor=self.approver)
        self.assertTrue(request.receipt_reference.startswith("SEN-RCPT-"))
        self.assertTrue(render_bank_transfer_document(request, receipt=True).startswith(b"%PDF"))

    def test_document_stories_use_titles_stable_references_and_no_clinical_data(self):
        proforma_text = self._story_text()
        self.assertIn("Proforma Invoice", proforma_text)
        self.assertIn(self.request.request_reference, proforma_text)
        self.assertNotIn("patient name:", proforma_text.lower())
        self.request = self._submit_and_verify()
        self.request = approve_bank_transfer(self.request, actor=self.approver)
        receipt_text = self._story_text(receipt=True)
        self.assertIn("Payment Receipt", receipt_text)
        self.assertIn(self.request.receipt_reference, receipt_text)
        self.assertNotIn("clinical", receipt_text.lower())

    def test_snapshot_identity_is_unchanged_when_live_profile_changes(self):
        profile = BillingProfile.objects.create(
            legal_entity_name="Live Identity", bank_name="Live Bank", bank_account_name="Live Account",
            bank_account_number="1111111111", currency="NGN",
        )
        before = self._story_text()
        profile.legal_entity_name = "New Live Identity"
        profile.save(update_fields=["legal_entity_name", "updated_at"])
        after = self._story_text()
        self.assertEqual(before, after)
        self.assertIn("Snapshot Legal Entity", after)
        self.assertNotIn("New Live Identity", after)

    def test_logo_failure_and_long_optional_content_render_safely(self):
        self.request.billing_snapshot["registered_address"] = "Long address " * 120
        self.request.billing_snapshot["transfer_instructions"] = "Detailed instruction " * 100
        self.request.customer_snapshot["address"] = "Partner address " * 100
        with patch("finance.documents.Path.is_file", return_value=False):
            document = render_bank_transfer_document(self.request)
        self.assertTrue(document.startswith(b"%PDF"))

    def test_pdf_endpoints_enforce_state_snapshot_and_organization_scope(self):
        self.client.force_login(self.partner_user)
        proforma = self.client.get(
            f"/api/finance/bank-transfer-funding/{self.request.id}/funding-request-pdf/"
        )
        self.assertEqual(proforma.status_code, 200)
        self.assertEqual(proforma["Content-Type"], "application/pdf")
        self.assertIn(self.request.request_reference, proforma["Content-Disposition"])
        self.assertEqual(
            self.client.get(f"/api/finance/bank-transfer-funding/{self.request.id}/receipt-pdf/").status_code,
            409,
        )
        self.request = self._submit_and_verify()
        self.request = approve_bank_transfer(self.request, actor=self.approver)
        receipt = self.client.get(f"/api/finance/bank-transfer-funding/{self.request.id}/receipt-pdf/")
        self.assertEqual(receipt.status_code, 200)
        self.assertIn(self.request.receipt_reference, receipt["Content-Disposition"])

        other = Organization.objects.create(clinic_id="OTHER-001", name="Other Hospital", organization_type="hospital")
        other_wallet = OrganizationWallet.objects.create(organization=other, currency="NGN")
        other_request = BankTransferFundingRequest.objects.create(
            wallet=other_wallet, requested_amount=Decimal("1000.00"), billing_snapshot=self.request.billing_snapshot,
            customer_snapshot={"name": other.name},
        )
        self.assertEqual(
            self.client.get(f"/api/finance/bank-transfer-funding/{other_request.id}/funding-request-pdf/").status_code,
            404,
        )

    def test_legacy_snapshot_failure_is_controlled_for_both_documents(self):
        self.request.billing_snapshot = {}
        self.request.customer_snapshot = {}
        self.request.save(update_fields=["billing_snapshot", "customer_snapshot", "updated_at"])
        self.client.force_login(self.partner_user)
        self.assertEqual(
            self.client.get(f"/api/finance/bank-transfer-funding/{self.request.id}/funding-request-pdf/").status_code,
            409,
        )
        self.request.status = BankTransferFundingRequest.Status.CREDITED
        self.request.receipt_reference = "SEN-RCPT-LEGACY"
        self.request.save(update_fields=["status", "receipt_reference", "updated_at"])
        self.assertEqual(
            self.client.get(f"/api/finance/bank-transfer-funding/{self.request.id}/receipt-pdf/").status_code,
            409,
        )

    def test_rejection_notifies_only_the_funding_organization(self):
        other_org = Organization.objects.create(
            clinic_id="HOSP-NOTIFY-OTHER", name="Other Hospital", organization_type="hospital"
        )
        other_user = get_user_model().objects.create_user(username="other-hospital-finance-user")
        UserOrganization.objects.create(user=other_user, organization=other_org)
        from .services import reject_bank_transfer

        reject_bank_transfer(self.request, "Reference could not be verified.", actor=self.approver)
        self.assertTrue(
            PartnerNotification.objects.filter(
                recipient=self.partner_user,
                notification_type="bank_transfer_rejected",
            ).exists()
        )
        self.assertFalse(PartnerNotification.objects.filter(recipient=other_user).exists())


class VersionedPricingAndSettlementTests(WalletEngineTests):
    def setUp(self):
        super().setUp()
        self.operator = get_user_model().objects.create_user(username="settlement-operator")
        self.approver = get_user_model().objects.create_user(username="settlement-approver")
        for user, role in [(self.operator, "finance_operator"), (self.approver, "finance_approver")]:
            user.groups.add(Group.objects.get_or_create(name=role)[0])
            UserSecurityProfile.objects.update_or_create(user=user, defaults={"is_internal_sentinel_staff": True})

    def test_contract_date_gap_recovers_only_with_covering_terms(self):
        assessment_date = self.contract.effective_from - timedelta(days=1)
        encounter = ScreeningEncounter.objects.create(
            encounter_id="ENC-CONTRACT-DATE-GAP", patient=self.encounter.patient,
            encounter_date=assessment_date, originating_organization=self.organization,
            source_type="hospital_referral", workflow_route="sentinel_managed", payment_responsibility="hospital",
        )
        match = EncounterFinancialRecord.objects.get(encounter=encounter)
        self.assertEqual(match.status, match.Status.EXCEPTION)
        self.assertIn(assessment_date.isoformat(), match.exception_reason)
        self.assertIsNone(match.pricing_rule_id)
        url = f"/api/finance/financial-records/{match.pk}/price/"
        client = APIClient()
        client.force_authenticate(self.operator)
        self.assertEqual(client.post(url, {"force": True}, format="json").status_code, 400)

        historical = PartnerContract.objects.create(
            organization=self.organization, name="Verified prior synthetic agreement",
            programme=self.contract.programme, status=PartnerContract.Status.ACTIVE,
            effective_from=assessment_date - timedelta(days=30), effective_to=assessment_date,
        )
        prior_price = PricingRule.objects.create(
            contract=historical, name="Verified prior tariff", service_type=self.rule.service_type,
            source_type=self.rule.source_type, effective_from=historical.effective_from,
            gross_amount=Decimal("12500.00"),
        )
        AllocationRule.objects.create(
            pricing_rule=prior_price, beneficiary_role=AllocationRule.BeneficiaryRole.SENTINEL,
            calculation_type=AllocationRule.CalculationType.FIXED, fixed_amount=Decimal("12500.00"),
        )
        recovered = client.post(url, {}, format="json")
        self.assertEqual(recovered.status_code, 200, recovered.data)
        match.refresh_from_db()
        self.assertEqual(match.pricing_rule_id, prior_price.pk)
        self.assertEqual(match.gross_amount, Decimal("12500.00"))
        self.assertEqual(match.status, match.Status.AWAITING_PAYMENT)
        self.assertEqual(match.encounter.encounter_date, assessment_date)
        self.assertFalse(match.wallet_ledger_entries.exists())
        self.record.refresh_from_db()
        self.assertEqual(self.record.pricing_rule_id, self.rule.pk)

    def test_verified_direct_receipt_posts_once_without_crediting_wallet(self):
        from tempfile import TemporaryDirectory
        from django.test import override_settings
        from finance.manual_receipts import record_verified_patient_receipt
        from finance.services import reconcile_finance_controls
        from payments.models import PaymentTransaction
        from django.urls import reverse

        self.rule.allocation_rules.filter(beneficiary_role=AllocationRule.BeneficiaryRole.CLINIC).update(is_active=False)
        self.rule.allocation_rules.filter(beneficiary_role=AllocationRule.BeneficiaryRole.SENTINEL).update(fixed_amount=Decimal("12500.00"))
        self.rule.allocation_rules.filter(beneficiary_role=AllocationRule.BeneficiaryRole.HOSPITAL).update(beneficiary_organization=self.organization)
        self.record = price_encounter(self.encounter, force=True)
        self.record.payer_type = self.record.PayerType.PATIENT
        self.record.payer_organization = None
        self.record.collector_type = self.record.CollectorType.SENTINEL
        self.record.collecting_organization = None
        self.record.save(update_fields=[
            "payer_type", "payer_organization", "collector_type", "collecting_organization",
        ])
        receipt = {
            "financial_record_id": self.record.pk,
            "amount": "15000.00",
            "method": self.record.PaymentMethod.BANK_TRANSFER,
            "reference": "Bank-12345",
            "currency": self.record.currency,
            "received_date": timezone.localdate().isoformat(),
            "evidence_description": "Matched synthetic bank statement entry",
        }
        with self.assertRaises(ValidationError):
            record_verified_patient_receipt(**receipt, verified_by=self.operator)
        with self.assertRaises(ValidationError):
            record_verified_patient_receipt(**{**receipt, "currency": "USD"}, verified_by=self.approver)

        client = APIClient()
        storage = TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.enterContext(override_settings(PRIVATE_CLINICAL_ASSETS_ROOT=storage.name, CLINICAL_ASSETS_USE_PRIVATE_OBJECT_STORAGE=False))
        url = f"/api/finance/financial-records/{self.record.pk}/verify-patient-receipt/"
        payload = {key: value for key, value in receipt.items() if key != "financial_record_id"}
        client.force_authenticate(self.operator)
        self.assertEqual(client.post(url, payload, format="json").status_code, 403)
        submit_url = url.replace("verify-patient-receipt", "submit-patient-receipt")
        self.assertEqual(client.post(submit_url, payload).status_code, 400)
        evidence = SimpleUploadedFile("receipt.pdf", b"synthetic bank receipt", content_type="application/pdf")
        submitted = client.post(submit_url, {**payload, "evidence": evidence})
        self.assertEqual(submitted.status_code, 201, submitted.data)
        self.assertFalse(PaymentTransaction.objects.exists())
        decision = {"receipt_id": submitted.data["id"], "decision": "approve"}
        self.operator.groups.add(Group.objects.get(name="finance_approver"))
        self.assertEqual(client.post(url, decision, format="json").status_code, 400)
        client.force_authenticate(self.approver)
        download_url = submit_url.replace("submit-patient-receipt/", f"patient-receipts/{submitted.data['id']}/evidence/")
        download = client.get(download_url)
        self.assertEqual(download.status_code, 200)
        self.assertEqual(b"".join(download.streaming_content), b"synthetic bank receipt")
        response = client.post(url, decision, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(client.post(url, decision, format="json").status_code, 200)
        replay = EncounterFinancialRecord.objects.get(pk=self.record.pk)
        self.assertEqual(replay.status, replay.Status.CAPTURED)
        self.assertEqual(replay.outstanding_amount, Decimal("0.00"))
        self.assertTrue(replay.financially_releasable)
        payment = PaymentTransaction.objects.get(provider="sentinel_manual", financial_record=self.record)
        self.assertEqual(payment.metadata["external_reference"], "BANK-12345")
        self.assertEqual(payment.received_amount, Decimal("15000.00"))
        self.assertEqual(payment.status, PaymentTransaction.Status.POSTED)
        self.assertEqual(payment.metadata["verified_by_id"], self.approver.pk)
        status_url = reverse("payment_status", kwargs={"reference": payment.reference})
        self.assertEqual(APIClient().get(status_url).status_code, 404)
        self.assertFalse(WalletLedgerEntry.objects.exists())
        with self.assertRaises(ValidationError):
            record_verified_patient_receipt(**{**receipt, "amount": "14000.00"}, verified_by=self.approver)
        self.assertEqual(PaymentTransaction.objects.count(), 1)
        self.assertTrue(reconcile_finance_controls()["ok"])
        partner_share = replay.allocations.get(beneficiary_role=AllocationRule.BeneficiaryRole.HOSPITAL)
        earn_financial_record_allocations(replay)
        batch = create_settlement_batch(
            self.organization, timezone.localdate(), timezone.localdate(), actor=self.operator,
        )
        self.assertEqual(batch.total_amount, Decimal("2500.00"))
        approve_settlement_batch(batch, actor=self.approver)
        payout_evidence = SimpleUploadedFile("pay-out.pdf", b"verified synthetic payout")
        paid = mark_settlement_batch_paid(batch, "DIRECT-PAYOUT-123", actor=self.operator, payment_evidence=payout_evidence)
        self.assertEqual(mark_settlement_batch_paid(batch, "DIRECT-PAYOUT-123", actor=self.operator).pk, paid.pk)
        self.assertEqual(payment.received_amount - paid.total_amount, Decimal("12500.00"))
        self.assertFalse(WalletLedgerEntry.objects.exists())
        self.assertTrue(reconcile_finance_controls()["ok"])
        EncounterAllocation.objects.filter(pk=partner_share.pk).update(status=EncounterAllocation.Status.EARNED)
        self.assertEqual(reconcile_finance_controls()["issues"][0]["code"], "SETTLEMENT_PAID_ALLOCATION_MISMATCH")
        PaymentTransaction.objects.filter(pk=payment.pk).update(received_amount=Decimal("14999.00"))
        self.assertIn("DIRECT_RECEIPT_POSTING_MISMATCH", {issue["code"] for issue in reconcile_finance_controls()["issues"]})

    def test_revision_with_unbalanced_allocations_preserves_previous_pricing(self):
        administrator = get_user_model().objects.create_user(username="pricing-administrator")
        administrator.groups.add(Group.objects.get_or_create(name="finance_admin")[0])
        UserSecurityProfile.objects.update_or_create(
            user=administrator, defaults={"is_internal_sentinel_staff": True},
        )
        self.client.force_login(administrator)
        original_end = self.rule.effective_to
        response = self.client.post(
            f"/api/finance/contracts/{self.contract.pk}/revise-pricing/",
            {
                "pricing_rules": [{
                    "name": self.rule.name,
                    "service_type": self.rule.service_type,
                    "gross_amount": "16000.00",
                    "effective_from": (self.rule.effective_from + timedelta(days=1)).isoformat(),
                }],
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("allocation_rules", response.json())
        self.rule.refresh_from_db()
        self.assertTrue(self.rule.is_active)
        self.assertEqual(self.rule.effective_to, original_end)
        self.assertFalse(self.rule.superseded_by.exists())

    def test_volume_tier_is_applied_and_frozen_in_snapshot(self):
        self.rule.max_monthly_volume = 1
        self.rule.save(update_fields=["max_monthly_volume", "updated_at"])
        tier = PricingRule.objects.create(
            contract=self.contract, name="Hospital volume tier", version=2,
            supersedes=self.rule, service_type="retinal_assessment",
            source_type="hospital_referral", min_monthly_volume=2,
            gross_amount=Decimal("12000.00"), effective_from=date(2026, 1, 1), priority=1,
        )
        AllocationRule.objects.create(
            pricing_rule=tier, beneficiary_role=AllocationRule.BeneficiaryRole.SENTINEL,
            calculation_type=AllocationRule.CalculationType.FIXED,
            fixed_amount=Decimal("12000.00"),
        )
        price_encounter(self.encounter, force=True)
        second_patient = Patient.objects.create(
            patient_id="PAT-VOLUME-2", first_name="Volume", last_name="Two",
            date_of_birth=date(1980, 1, 1), sex="female",
        )
        second_encounter = ScreeningEncounter.objects.create(
            encounter_id="ENC-VOLUME-2", patient=second_patient, encounter_date=timezone.localdate(),
            originating_organization=self.organization, source_type="hospital_referral",
            workflow_route="sentinel_managed", payment_responsibility="hospital",
        )
        second_record = price_encounter(second_encounter, force=True)
        self.assertEqual(second_record.gross_amount, Decimal("12000.00"))
        self.assertEqual(second_record.pricing_snapshot["pricing_rule_version"], 2)
        self.assertEqual(second_record.pricing_snapshot["min_monthly_volume"], 2)

    def _earned_allocations(self):
        top_up_wallet(self.wallet, Decimal("15000.00"), "settlement-topup")
        reservation = reserve_wallet_funds(
            self.wallet, self.record, Decimal("15000.00"), "settlement-reserve"
        )
        capture_wallet_reservation(reservation, idempotency_key="settlement-capture")
        earn_financial_record_allocations(self.record)
        allocation = self.record.allocations.filter(
            beneficiary_role=AllocationRule.BeneficiaryRole.HOSPITAL
        ).first()
        allocation.beneficiary_organization = self.organization
        allocation.save(update_fields=["beneficiary_organization", "updated_at"])

    def test_settlement_requires_evidence_and_prevents_duplicate_reference(self):
        self._earned_allocations()
        batch = create_settlement_batch(
            self.organization, timezone.localdate(), timezone.localdate(), actor=self.operator
        )
        approve_settlement_batch(batch, actor=self.approver)
        with self.assertRaisesMessage(ValidationError, "Payment evidence"):
            mark_settlement_batch_paid(batch, "PAY-001", actor=self.operator)
        evidence = SimpleUploadedFile("payment.pdf", b"paid", content_type="application/pdf")
        paid = mark_settlement_batch_paid(batch, "PAY-001", actor=self.operator, payment_evidence=evidence)
        self.assertEqual(paid.status, SettlementBatch.Status.PAID)
        self.assertTrue(paid.payment_evidence.name)

    def test_cancel_draft_settlement_releases_allocations_for_one_replacement(self):
        self._earned_allocations()
        batch = create_settlement_batch(self.organization, timezone.localdate(), timezone.localdate(), actor=self.operator)
        self.assertEqual(
            EncounterAllocation.objects.filter(
                settlement_items__batch=batch,
                status=EncounterAllocation.Status.EARNED,
            ).count(), 1,
        )
        cancel_settlement_batch(batch, "Payment details need correction", actor=self.operator)
        batch.refresh_from_db()
        self.assertEqual(batch.status, SettlementBatch.Status.CANCELLED)
        self.assertEqual(
            EncounterAllocation.objects.filter(
                settlement_items__batch=batch, status=EncounterAllocation.Status.EARNED,
            ).count(), 1,
        )
        replacement = create_settlement_batch(
            self.organization, timezone.localdate(), timezone.localdate(), actor=self.operator
        )
        self.assertNotEqual(replacement.pk, batch.pk)
        self.assertEqual(replacement.items.count(), 1)
        with self.assertRaisesMessage(ValidationError, "No unsettled allocations"):
            create_settlement_batch(self.organization, timezone.localdate(), timezone.localdate(), actor=self.operator)

    def test_approved_settlement_cannot_be_cancelled_or_edited(self):
        self._earned_allocations()
        batch = create_settlement_batch(self.organization, timezone.localdate(), timezone.localdate(), actor=self.operator)
        original_total = batch.total_amount
        original_items = list(batch.items.values_list("allocation_id", "amount", "currency"))
        approve_settlement_batch(batch, actor=self.approver)
        with self.assertRaisesMessage(ValidationError, "Only draft settlement"):
            cancel_settlement_batch(batch, "Operator cannot undo approval", actor=self.operator)
        batch.refresh_from_db()
        self.assertEqual(batch.status, SettlementBatch.Status.APPROVED)
        self.assertEqual(batch.total_amount, original_total)
        self.assertEqual(
            list(batch.items.values_list("allocation_id", "amount", "currency")),
            original_items,
        )

    def test_paid_settlement_cannot_be_cancelled(self):
        self._earned_allocations()
        batch = create_settlement_batch(self.organization, timezone.localdate(), timezone.localdate(), actor=self.operator)
        approve_settlement_batch(batch, actor=self.approver)
        evidence = SimpleUploadedFile("paid.pdf", b"paid", content_type="application/pdf")
        mark_settlement_batch_paid(batch, "PAY-CANCEL-GUARD", actor=self.operator, payment_evidence=evidence)
        with self.assertRaisesMessage(ValidationError, "Only draft settlement"):
            cancel_settlement_batch(batch, "Paid history is immutable", actor=self.operator)

    def test_repeated_draft_cancellation_is_rejected(self):
        self._earned_allocations()
        batch = create_settlement_batch(self.organization, timezone.localdate(), timezone.localdate(), actor=self.operator)
        cancel_settlement_batch(batch, "First cancellation", actor=self.operator)
        with self.assertRaisesMessage(ValidationError, "Only draft settlement"):
            cancel_settlement_batch(batch, "Second cancellation", actor=self.operator)


class ServiceAllowanceTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(
            clinic_id="HOSP-ALLOW", name="Allowance Hospital", organization_type="hospital"
        )
        self.patient = Patient.objects.create(
            patient_id="PAT-FIN-ALLOW-1", first_name="First", last_name="Patient",
            date_of_birth=date(1980, 1, 1), sex="female",
        )
        self.encounter = ScreeningEncounter.objects.create(
            encounter_id="ENC-FIN-ALLOW-1", patient=self.patient,
            encounter_date=timezone.localdate(), originating_organization=self.organization,
            source_type="hospital_referral", workflow_route="sentinel_managed",
            payment_responsibility="hospital",
        )
        self.contract = PartnerContract.objects.create(
            organization=self.organization, name="Allowance Contract",
            programme="diabetic_screening", status=PartnerContract.Status.ACTIVE,
            effective_from=date(2026, 1, 1),
        )
        rule = PricingRule.objects.create(
            contract=self.contract, name="Allowance Price", service_type="retinal_assessment",
            source_type="hospital_referral", gross_amount=Decimal("15000.00"),
            effective_from=date(2026, 1, 1),
        )
        AllocationRule.objects.create(
            pricing_rule=rule, beneficiary_role=AllocationRule.BeneficiaryRole.SENTINEL,
            calculation_type=AllocationRule.CalculationType.FIXED,
            fixed_amount=Decimal("15000.00"),
        )
        self.record = price_encounter(self.encounter)
        self.wallet = OrganizationWallet.objects.create(
            organization=self.organization, currency="NGN", credit_limit=Decimal("0.00")
        )
        self.user = get_user_model().objects.create_user(username="allowance-approver")
        self.allowance = ServiceAllowance.objects.create(
            organization=self.organization,
            contract=self.contract,
            name="Temporary service authority",
            currency="NGN",
            monetary_limit=Decimal("30000.00"),
            patient_limit=2,
            valid_from=timezone.localdate(),
            expires_at=timezone.now() + timedelta(days=30),
        )
        approve_service_allowance(self.allowance, actor=self.user)

    def test_allowance_reservation_never_credits_or_releases(self):
        reservation = reserve_service_allowance(self.record, actor=self.user)
        self.record.refresh_from_db()
        self.assertEqual(reservation.status, ServiceAllowanceReservation.Status.ACTIVE)
        self.assertEqual(self.record.status, EncounterFinancialRecord.Status.APPROVED_CREDIT)
        self.assertFalse(self.record.financially_releasable)
        self.assertEqual(self.wallet.available_balance, Decimal("0.00"))
        self.assertEqual(WalletLedgerEntry.objects.count(), 0)

    def test_patient_and_monetary_limits_cannot_be_exceeded(self):
        reserve_service_allowance(self.record, actor=self.user)
        second_patient = Patient.objects.create(
            patient_id="PAT-FIN-ALLOW-2", first_name="Second", last_name="Patient",
            date_of_birth=date(1981, 1, 1), sex="male",
        )
        second_encounter = ScreeningEncounter.objects.create(
            encounter_id="ENC-FIN-ALLOW-2", patient=second_patient,
            encounter_date=timezone.localdate(), originating_organization=self.organization,
            source_type="hospital_referral", workflow_route="sentinel_managed",
            payment_responsibility="hospital",
        )
        second_record = EncounterFinancialRecord.objects.get(encounter=second_encounter)
        if second_record.status in {EncounterFinancialRecord.Status.UNPRICED, EncounterFinancialRecord.Status.EXCEPTION}:
            second_record = price_encounter(second_encounter, force=True)
        reserve_service_allowance(second_record, actor=self.user)
        third_patient = Patient.objects.create(
            patient_id="PAT-FIN-ALLOW-3", first_name="Third", last_name="Patient",
            date_of_birth=date(1982, 1, 1), sex="female",
        )
        third_encounter = ScreeningEncounter.objects.create(
            encounter_id="ENC-FIN-ALLOW-3", patient=third_patient,
            encounter_date=timezone.localdate(), originating_organization=self.organization,
            source_type="hospital_referral", workflow_route="sentinel_managed",
            payment_responsibility="hospital",
        )
        third_record = EncounterFinancialRecord.objects.get(encounter=third_encounter)
        if third_record.status in {EncounterFinancialRecord.Status.UNPRICED, EncounterFinancialRecord.Status.EXCEPTION}:
            third_record = price_encounter(third_encounter, force=True)
        with self.assertRaisesMessage(ValidationError, "sufficient monetary and patient capacity"):
            reserve_service_allowance(third_record, actor=self.user)

    def test_expired_allowance_cannot_be_reserved(self):
        self.allowance.expires_at = timezone.now() - timedelta(minutes=1)
        self.allowance.save(update_fields=["expires_at", "updated_at"])
        with self.assertRaisesMessage(ValidationError, "No active service allowance"):
            reserve_service_allowance(self.record, actor=self.user)

    def test_real_funding_replaces_allowance_then_capture_can_proceed(self):
        allowance_reservation = reserve_service_allowance(self.record, actor=self.user)
        top_up_wallet(self.wallet, Decimal("15000.00"), "allowance-real-funding")
        wallet_reservation = fund_allowance_reservation(self.record, actor=self.user)
        allowance_reservation.refresh_from_db()
        self.record.refresh_from_db()
        self.assertEqual(allowance_reservation.status, ServiceAllowanceReservation.Status.FUNDED)
        self.assertEqual(wallet_reservation.status, WalletReservation.Status.ACTIVE)
        self.assertFalse(self.record.financially_releasable)
        capture_finance_for_hospital_publication(self.encounter, actor=self.user)
        self.record.refresh_from_db()
        self.assertTrue(self.record.financially_releasable)

    def test_publication_remains_held_while_allowance_is_unfunded(self):
        reserve_service_allowance(self.record, actor=self.user)
        with self.assertRaisesMessage(ValidationError, "PAYMENT_REQUIRED"):
            capture_finance_for_hospital_publication(self.encounter, actor=self.user)


class FinanceControlTests(TestCase):
    def setUp(self):
        FinanceEngineTests.setUp(self)
        self.record = price_encounter(self.encounter)
        self.wallet = OrganizationWallet.objects.create(
            organization=self.organization, currency="NGN", credit_limit=Decimal("0.00")
        )
        User = get_user_model()
        self.maker = User.objects.create_user(username="finance-maker")
        self.checker = User.objects.create_user(username="finance-checker")
        top_up_wallet(self.wallet, Decimal("20000.00"), "control-opening")

    def _request(self, **overrides):
        values = {
            "action_type": FinanceActionRequest.ActionType.ADJUSTMENT,
            "wallet": self.wallet, "amount": Decimal("1000.00"),
            "reason": "Correct verified posting error", "external_reference": "FIN-CORR-001",
            "idempotency_key": "finance-control-001", "requested_by": self.maker,
        }
        values.update(overrides)
        return create_finance_action_request(**values)

    def test_request_does_not_change_wallet_until_approved(self):
        before = self.wallet.available_balance
        request = self._request()
        self.assertEqual(request.status, FinanceActionRequest.Status.PENDING)
        self.assertEqual(self.wallet.available_balance, before)
        self.assertEqual(FinanceControlAudit.objects.filter(action_request=request).count(), 1)

    def test_maker_cannot_approve_own_request(self):
        with self.assertRaises(ValidationError):
            approve_finance_action_request(self._request(), decided_by=self.maker)

    def test_checker_approval_posts_one_compensating_entry(self):
        approved = approve_finance_action_request(self._request(), decided_by=self.checker)
        self.assertEqual(approved.posted_entry.available_delta, Decimal("1000.00"))
        again = approve_finance_action_request(approved, decided_by=self.checker)
        self.assertEqual(again.posted_entry_id, approved.posted_entry_id)

    def test_rejection_posts_no_ledger_entry(self):
        rejected = reject_finance_action_request(
            self._request(), decided_by=self.checker, reason="Evidence does not match"
        )
        self.assertEqual(rejected.status, FinanceActionRequest.Status.REJECTED)
        self.assertIsNone(rejected.posted_entry_id)

    def test_paid_allocation_blocks_financial_correction(self):
        allocation = self.record.allocations.first()
        allocation.status = EncounterAllocation.Status.SETTLED
        allocation.save(update_fields=["status", "updated_at"])
        with self.assertRaises(ValidationError):
            self._request(financial_record=self.record)

    def test_reconciliation_is_read_only_and_clean(self):
        result = reconcile_finance_controls()
        self.assertTrue(result["ok"])
        self.assertEqual(result["issue_count"], 0)


class FinanceApiCapabilityTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = get_user_model().objects.create_user(username="finance-api-user")

    def assign(self, *groups, internal=True):
        self.user.groups.clear()
        for name in groups:
            self.user.groups.add(Group.objects.get_or_create(name=name)[0])
        profile, _ = UserSecurityProfile.objects.get_or_create(user=self.user)
        profile.is_internal_sentinel_staff = internal
        profile.save(update_fields=["is_internal_sentinel_staff"])
        self.client.force_authenticate(self.user)

    def test_viewer_receives_read_only_capabilities(self):
        self.assign("finance_viewer")
        response = self.client.get("/api/finance/capabilities/")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["can_view"])
        self.assertFalse(response.data["can_operate"])
        self.assertFalse(response.data["can_approve"])
        self.assertFalse(response.data["can_administer"])

    def test_operator_can_prepare_but_not_approve(self):
        self.assign("finance_operator")
        response = self.client.get("/api/finance/capabilities/")
        self.assertTrue(response.data["can_verify"])
        self.assertTrue(response.data["can_prepare_settlements"])
        self.assertTrue(response.data["can_mark_settlements_paid"])
        self.assertFalse(response.data["can_approve_settlements"])
        self.assertFalse(response.data["can_administer"])

    def test_approver_can_decide_but_not_configure(self):
        self.assign("finance_approver")
        response = self.client.get("/api/finance/capabilities/")
        self.assertTrue(response.data["can_decide_corrections"])
        self.assertTrue(response.data["can_approve_settlements"])
        self.assertFalse(response.data["can_mark_settlements_paid"])
        self.assertFalse(response.data["can_operate"])
        self.assertFalse(response.data["can_configure_pricing"])

    def test_finance_admin_does_not_inherit_operator_or_approver(self):
        self.assign("finance_admin")
        response = self.client.get("/api/finance/capabilities/")
        self.assertTrue(response.data["can_administer"])
        self.assertTrue(response.data["can_configure_pricing"])
        self.assertFalse(response.data["can_operate"])
        self.assertFalse(response.data["can_approve"])
        self.assertFalse(response.data["can_mark_settlements_paid"])

    def test_internal_marker_and_exact_group_are_both_required(self):
        self.assign("finance_operator", internal=False)
        response = self.client.get("/api/finance/capabilities/")
        self.assertFalse(response.data["can_operate"])
        self.assign("finance_approver", internal=False)
        response = self.client.get("/api/finance/capabilities/")
        self.assertFalse(response.data["can_approve"])

    def test_viewer_can_list_but_cannot_create_wallets(self):
        self.assign("finance_viewer")
        self.assertEqual(self.client.get("/api/finance/wallets/").status_code, 200)
        self.assertEqual(self.client.post("/api/finance/wallets/", {}).status_code, 403)

    def test_only_finance_admin_can_change_billing_profile(self):
        payload = {
            "legal_entity_name": "Afriophthalmics", "trading_name": "Sentinel",
            "bank_name": "Test Bank", "bank_account_name": "Afriophthalmics",
            "bank_account_number": "0000000000", "currency": "NGN", "is_active": True,
        }
        self.assign("finance_viewer")
        self.assertEqual(self.client.post("/api/finance/billing-profile/", payload).status_code, 403)
        self.assign("finance_admin")
        response = self.client.post("/api/finance/billing-profile/", payload)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(BillingProfile.objects.count(), 1)

    def test_finance_admin_can_patch_existing_billing_profile_without_duplicate(self):
        self.assign("finance_admin")
        profile = BillingProfile.objects.create(
            legal_entity_name="Original", trading_name="Sentinel", bank_name="Test Bank",
            bank_account_name="Original", bank_account_number="0000000000", currency="NGN",
        )
        response = self.client.patch(
            f"/api/finance/billing-profile/{profile.id}/",
            {"legal_entity_name": "Updated Legal Entity"}, format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(BillingProfile.objects.count(), 1)
        profile.refresh_from_db()
        self.assertEqual(profile.legal_entity_name, "Updated Legal Entity")

    def test_duplicate_active_billing_profile_remains_blocked(self):
        self.assign("finance_admin")
        BillingProfile.objects.create(
            legal_entity_name="Existing", bank_name="Test Bank", bank_account_name="Existing",
            bank_account_number="0000000000", currency="NGN",
        )
        response = self.client.post("/api/finance/billing-profile/", {
            "legal_entity_name": "Duplicate", "trading_name": "Sentinel", "bank_name": "Test Bank",
            "bank_account_name": "Duplicate", "bank_account_number": "1111111111",
            "currency": "NGN", "is_active": True,
        }, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(BillingProfile.objects.count(), 1)


class FinanceGroupProvisioningTests(TestCase):
    def test_group_provisioning_is_idempotent_and_preserves_membership(self):
        migration = importlib.import_module("finance.migrations.0012_provision_finance_groups")
        user = get_user_model().objects.create_user(username="existing-finance-member")
        group, _ = Group.objects.get_or_create(name="finance_viewer")
        user.groups.add(group)
        migration.provision_finance_groups(importlib.import_module("django.apps").apps, None)
        migration.provision_finance_groups(importlib.import_module("django.apps").apps, None)
        self.assertEqual(Group.objects.filter(name__in=migration.FINANCE_GROUPS).count(), 5)
        self.assertEqual(Group.objects.filter(name="finance_viewer").count(), 1)
        self.assertTrue(user.groups.filter(name="finance_viewer").exists())
        self.assertEqual(user.groups.count(), 1)


class PricingRevisionAllocationRegressionTests(TestCase):
    def test_revision_carries_single_full_fixed_allocation_to_new_gross(self):
        from finance.views import PartnerContractViewSet

        clinic = Organization.objects.create(
            clinic_id="CLINIC-REVISION-ALLOC",
            name="Revision Allocation Clinic",
            organization_type="clinic",
        )
        contract = PartnerContract.objects.create(
            organization=clinic,
            name="Combined Assessment Agreement",
            programme="combined_assessment",
            status=PartnerContract.Status.ACTIVE,
            effective_from=date(2026, 1, 1),
        )
        current = PricingRule.objects.create(
            contract=contract,
            name="Combined assessment pricing",
            service_type="combined_assessment",
            source_type="clinic_direct",
            payment_responsibility="clinic",
            gross_amount=Decimal("15000.00"),
            effective_from=date(2026, 1, 1),
        )
        source = AllocationRule.objects.create(
            pricing_rule=current,
            beneficiary_role=AllocationRule.BeneficiaryRole.SENTINEL,
            beneficiary_organization=clinic,
            calculation_type=AllocationRule.CalculationType.FIXED,
            fixed_amount=Decimal("15000.00"),
        )
        replacement = PricingRule.objects.create(
            contract=contract,
            name="Combined assessment pricing",
            version=2,
            supersedes=current,
            service_type="combined_assessment",
            source_type="clinic_direct",
            payment_responsibility="clinic",
            gross_amount=Decimal("12500.00"),
            effective_from=date(2026, 9, 30),
        )

        PartnerContractViewSet._clone_revision_allocations(current, replacement)

        cloned = replacement.allocation_rules.get()
        self.assertNotEqual(cloned.pk, source.pk)
        self.assertEqual(cloned.fixed_amount, Decimal("12500.00"))
        self.assertEqual(cloned.beneficiary_role, source.beneficiary_role)
        self.assertEqual(cloned.beneficiary_organization_id, source.beneficiary_organization_id)

    def test_finance_exception_keeps_clinic_direct_identity(self):
        clinic = Organization.objects.create(
            clinic_id="CLINIC-EXCEPTION-IDENTITY",
            name="Exception Identity Clinic",
            organization_type="clinic",
        )
        patient = Patient.objects.create(
            patient_id="PAT-EXCEPTION-IDENTITY",
            first_name="Exception",
            last_name="Identity",
            date_of_birth=date(1980, 1, 1),
            sex="female",
        )
        contract = PartnerContract.objects.create(
            organization=clinic,
            name="Combined Assessment Agreement",
            programme="combined_assessment",
            status=PartnerContract.Status.ACTIVE,
            effective_from=date(2026, 1, 1),
        )
        PricingRule.objects.create(
            contract=contract,
            name="Broken combined pricing",
            service_type="combined_assessment",
            source_type="clinic_direct",
            payment_responsibility="clinic",
            gross_amount=Decimal("12500.00"),
            effective_from=date(2026, 1, 1),
        )

        encounter = ScreeningEncounter.objects.create(
            encounter_id="ENC-EXCEPTION-IDENTITY",
            patient=patient,
            encounter_date=timezone.localdate(),
            originating_organization=clinic,
            source_type="clinic_direct",
            workflow_route="sentinel_managed",
            payment_responsibility="clinic",
            programme="combined_assessment",
            service_package=ScreeningEncounter.ServicePackage.COMBINED,
            encounter_type="combined_assessment",
        )

        record = EncounterFinancialRecord.objects.get(encounter=encounter)
        self.assertEqual(record.status, EncounterFinancialRecord.Status.EXCEPTION)
        self.assertEqual(record.service_pathway, EncounterFinancialRecord.ServicePathway.CLINIC_DIRECT)
        self.assertEqual(record.payer_type, EncounterFinancialRecord.PayerType.ORGANIZATION)
        self.assertEqual(record.payment_method, EncounterFinancialRecord.PaymentMethod.WALLET)
        self.assertIn("Allocation rules total", record.exception_reason)
