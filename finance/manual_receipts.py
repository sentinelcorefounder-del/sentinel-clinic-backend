"""Audited capture of an already-received, verified patient payment.

This service deliberately does not price encounters, alter contracts, or move money.
Call only after a finance approver has verified external bank/POS evidence.
"""
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone
from django.utils.dateparse import parse_date
from payments.models import PaymentTransaction
from .models import EncounterFinancialRecord, EncounterSponsorship, FinancialAuditLog
from .permissions import has_internal_finance_role
from .services import recognize_service_partner_earning


def record_verified_patient_receipt(*, financial_record_id, amount, method, reference,
                                    verified_by, evidence_description, currency, received_date):
    """Capture a fully paid patient encounter once, with immutable audit evidence.

    A caller must first correct the encounter's payer/contract and use the
    existing pricing workflow. This intentionally refuses to override pricing.
    """
    if not verified_by or not getattr(verified_by, 'pk', None) or not getattr(verified_by, 'is_active', False):
        raise ValidationError('An authenticated, active finance verifier is required.')
    if not has_internal_finance_role(verified_by, 'approver'):
        raise ValidationError('An internal Sentinel finance approver is required.')
    if method not in {EncounterFinancialRecord.PaymentMethod.BANK_TRANSFER,
                      EncounterFinancialRecord.PaymentMethod.POS}:
        raise ValidationError('Only verified bank transfer or Sentinel POS receipts are supported.')
    if not all(isinstance(value, str) for value in (reference, evidence_description, currency)):
        raise ValidationError('Receipt reference, currency and evidence are required.')
    reference = (reference or '').strip().upper()
    evidence_description = (evidence_description or '').strip()
    if not 6 <= len(reference) <= 120 or not 12 <= len(evidence_description) <= 2000:
        raise ValidationError('A transaction reference and descriptive evidence are required.')
    try:
        amount = Decimal(str(amount))
        received_date = parse_date(str(received_date))
        if not amount.is_finite() or amount <= 0 or amount != amount.quantize(Decimal('0.01')):
            raise ValidationError('Payment amount must be positive and in whole minor units.')
        amount = amount.quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError, TypeError):
        raise ValidationError('Invalid payment amount or receipt date.')
    if not received_date or received_date > timezone.localdate():
        raise ValidationError('Receipt date is required and cannot be in the future.')
    currency = (currency or '').strip().upper()
    posting_reference = 'MANUAL-' + sha256(reference.encode()).hexdigest().upper()

    with transaction.atomic():
        record = EncounterFinancialRecord.objects.select_for_update().get(pk=financial_record_id)
        existing = PaymentTransaction.objects.filter(reference=posting_reference).first()
        if existing:
            if (
                existing.provider == 'sentinel_manual' and existing.status == PaymentTransaction.Status.POSTED
                and existing.financial_record_id == record.pk and existing.received_amount == amount
                and existing.currency == currency and existing.metadata.get('method') == method
                and existing.metadata.get('received_date') == received_date.isoformat()
                and existing.metadata.get('evidence_description') == evidence_description
            ):
                return record
            raise ValidationError('This transaction reference has already been recorded.')
        if record.disposition != record.Disposition.STANDARD:
            raise ValidationError('Complimentary records cannot use manual receipt capture.')
        if record.payer_type != record.PayerType.PATIENT or record.payer_organization_id is not None:
            raise ValidationError('Record must be priced as patient-funded, not clinic-wallet-funded.')
        if record.collector_type != record.CollectorType.SENTINEL or record.collecting_organization_id:
            raise ValidationError('Receipt must have been collected directly by Sentinel.')
        if not record.contract_id or not record.pricing_rule_id or not record.priced_at:
            raise ValidationError('Resolve contract and price encounter before capturing payment.')
        if record.currency.upper() != currency:
            raise ValidationError('Receipt currency must match the priced record.')
        if EncounterSponsorship.objects.filter(
            financial_record=record,
            status__in=[EncounterSponsorship.Status.APPROVED, EncounterSponsorship.Status.CAPTURED],
        ).exists():
            raise ValidationError('This encounter has approved Sentinel sponsorship.')
        if record.status != record.Status.AWAITING_PAYMENT or record.captured_at is not None:
            raise ValidationError('Only an unpaid, priced record may be captured.')
        if amount != record.gross_amount or record.outstanding_amount != amount:
            raise ValidationError('Receipt must equal the full priced amount; no silent partial/overpayments.')
        allocation_total = record.allocations.aggregate(total=Sum('amount'))['total']
        if allocation_total != amount or record.allocated_amount != amount:
            raise ValidationError('Financial allocations must be complete before payment capture.')
        if FinancialAuditLog.objects.filter(action='verified_patient_receipt', details__reference__iexact=reference).exists():
            raise ValidationError('This transaction reference has already been recorded.')
        previous = record.status
        now = timezone.now()
        try:
            with transaction.atomic():
                payment = PaymentTransaction.objects.create(
                    provider='sentinel_manual', reference=posting_reference,
                    purpose=PaymentTransaction.Purpose.ENCOUNTER_PAYMENT,
                    status=PaymentTransaction.Status.POSTED, financial_record=record,
                    currency=currency, expected_amount=amount, received_amount=amount,
                    verified_at=now, posted_at=now,
                    metadata={
                        'method': method, 'received_date': received_date.isoformat(), 'external_reference': reference,
                        'evidence_description': evidence_description, 'verified_by_id': verified_by.pk,
                    },
                )
        except IntegrityError as exc:
            if PaymentTransaction.objects.filter(reference=posting_reference).exists():
                raise ValidationError('This transaction reference has already been recorded.') from exc
            raise
        record.payment_method = method
        record.status = record.Status.CAPTURED
        record.outstanding_amount = Decimal('0.00')
        record.financially_releasable = True
        record.secured_at = now
        record.captured_at = now
        record.save(update_fields=['payment_method', 'status', 'outstanding_amount',
                                   'financially_releasable', 'secured_at', 'captured_at', 'updated_at'])
        FinancialAuditLog.objects.create(
            financial_record=record, action='verified_patient_receipt',
            previous_status=previous, new_status=record.status, actor=verified_by,
            details={'reference': reference, 'method': method, 'amount': str(amount),
                     'payment_transaction_id': payment.pk, 'currency': currency,
                     'received_date': received_date.isoformat(),
                     'evidence_description': evidence_description,
                     'verified_at': now.isoformat()},
        )
        recognize_service_partner_earning(record, trigger_source='verified_patient_receipt')
        return record
