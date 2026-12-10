from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import OperationalError, transaction
from django.db.models import Q, Sum

from .models import OrganizationWallet, WalletLedgerEntry


CREDIT = "treasury_to_operating_credit"
CAPTURE_RETURN = "captured_prefunding_return"
UNUSED_DEBIT = "unused_prefunding_debit"
UNUSED_CREDIT = "unused_prefunding_return"


class PrefundingAttributionError(ValidationError):
    pass


def _unattributed():
    return PrefundingAttributionError("Treasury funding ownership cannot be verified. Refer this pool for finance reconciliation.")


def linked_returns(credit):
    return credit.follow_up_entries.filter(
        entry_type=WalletLedgerEntry.EntryType.TRANSFER, available_delta__gt=0,
        metadata__direction__in=[CAPTURE_RETURN, UNUSED_CREDIT],
    )


def remaining_prefunding(credit):
    returned = linked_returns(credit).aggregate(total=Sum("available_delta"))["total"] or Decimal("0.00")
    return credit.available_delta - returned


def _valid_credit(credit, wallet_id, treasury_id, currency):
    debit = credit.related_entry
    return (
        credit.wallet_id == wallet_id and credit.currency == currency
        and credit.entry_type == WalletLedgerEntry.EntryType.TRANSFER
        and credit.available_delta > 0 and credit.reserved_delta == 0
        and credit.metadata.get("sentinel_treasury_prefunding") is True
        and credit.metadata.get("direction") == CREDIT
        and credit.metadata.get("treasury_wallet_id") == treasury_id
        and credit.metadata.get("target_wallet_id") == wallet_id
        and debit is not None and debit.wallet_id == treasury_id and debit.currency == currency
        and debit.entry_type == credit.entry_type and debit.available_delta == -credit.available_delta
        and debit.reserved_delta == 0 and debit.metadata.get("sentinel_treasury_prefunding") is True
        and debit.metadata.get("direction") == "treasury_to_operating_debit"
        and debit.metadata.get("target_wallet_id") == wallet_id
        and not debit.follow_up_entries.filter(metadata__direction=CREDIT).exclude(pk=credit.pk).exists()
    )


def returnable_prefunding(credit, wallet, treasury):
    """Prove availability from original transfer and explicit ledger lineage."""
    from .services import is_eligible_sentinel_treasury_wallet

    if not wallet.is_active or not is_eligible_sentinel_treasury_wallet(treasury):
        raise _unattributed()
    if credit.currency != wallet.currency or credit.currency != treasury.currency:
        raise _unattributed()
    if not _valid_credit(credit, wallet.pk, treasury.pk, wallet.currency):
        raise _unattributed()

    remaining = remaining_prefunding(credit)
    if remaining < 0:
        raise _unattributed()
    if remaining == 0:
        return remaining
    if wallet.reservations.filter(amount__gt=0).exclude(status__in=["captured", "released", "cancelled"]).exists():
        raise ValidationError("Close outstanding reservations before returning unused prefunding.")
    if wallet.reserved_balance != 0:
        raise _unattributed()

    entries = wallet.ledger_entries.filter(
        Q(created_at__gt=credit.created_at) | Q(created_at=credit.created_at, pk__gt=credit.pk),
    )
    releases = WalletLedgerEntry.EntryType
    for entry in entries.filter(Q(available_delta__lt=0) | Q(reserved_delta__lt=0)):
        direction = entry.metadata.get("direction")
        if entry.entry_type in {releases.SERVICE_RESERVATION, releases.RESERVATION_RELEASE}:
            if not entry.reservation_id or entry.available_delta != -entry.reserved_delta:
                raise _unattributed()
        elif entry.entry_type == releases.SERVICE_CAPTURE:
            returns = WalletLedgerEntry.objects.filter(
                reservation_id=entry.reservation_id, metadata__capture_entry_id=entry.pk,
                metadata__direction=CAPTURE_RETURN,
            ).select_related("related_entry__related_entry")
            total = Decimal("0.00")
            for returned in returns:
                pool = returned.related_entry
                if (not pool or not _valid_credit(pool, wallet.pk, returned.wallet_id, wallet.currency)
                        or returned.entry_type != releases.TRANSFER or returned.reserved_delta != 0
                        or returned.available_delta <= 0 or returned.currency != wallet.currency
                        or returned.financial_record_id != entry.financial_record_id
                        or returned.metadata.get("prefunding_credit_entry_id") != pool.pk
                        or returned.metadata.get("source_wallet_id") != wallet.pk):
                    raise _unattributed()
                total += returned.available_delta
            if not entry.reservation_id or entry.available_delta != 0 or total != -entry.reserved_delta:
                raise _unattributed()
        elif direction == UNUSED_DEBIT:
            pool = entry.related_entry
            if not pool or not _valid_credit(pool, wallet.pk, pool.metadata.get("treasury_wallet_id"), wallet.currency):
                raise _unattributed()
            matching = WalletLedgerEntry.objects.filter(
                related_entry=pool, wallet_id=pool.metadata.get("treasury_wallet_id"), entry_type=releases.TRANSFER,
                available_delta=-entry.available_delta, currency=wallet.currency, reserved_delta=0,
                metadata__direction=UNUSED_CREDIT, metadata__operating_debit_id=entry.pk,
            )
            if entry.entry_type != releases.TRANSFER or entry.reserved_delta != 0 or matching.count() != 1:
                raise _unattributed()
        else:
            raise _unattributed()

    for returned in linked_returns(credit):
        if returned.wallet_id != treasury.pk or returned.currency != credit.currency or returned.reserved_delta != 0:
            raise _unattributed()
    if wallet.available_balance < remaining:
        raise _unattributed()
    return remaining


def lock_prefunding_wallets(wallet_id, credit):
    treasury_id = credit.metadata.get("treasury_wallet_id")
    if not isinstance(treasury_id, int) or treasury_id == wallet_id:
        raise _unattributed()
    wallet = OrganizationWallet.objects.select_for_update().get(pk=wallet_id)
    try:
        with transaction.atomic():
            treasury = OrganizationWallet.objects.select_for_update(nowait=True).get(pk=treasury_id)
    except OrganizationWallet.DoesNotExist as exc:
        raise _unattributed() from exc
    except OperationalError as exc:
        if getattr(exc.__cause__, "sqlstate", None) != "55P03":
            raise
        raise ValidationError("Treasury is busy. Retry the return after the current transaction finishes.") from exc
    return wallet, treasury


def post_prefunding_return(request, wallet, treasury, actor):
    credit = request.related_entry
    if request.amount <= 0 or request.amount > returnable_prefunding(credit, wallet, treasury):
        raise ValidationError("Return amount exceeds verified unused Treasury prefunding.")
    metadata = {
        "finance_action_request_id": request.pk, "prefunding_credit_entry_id": credit.pk,
        "sentinel_treasury_prefunding": True,
    }
    common = dict(
        entry_type=WalletLedgerEntry.EntryType.TRANSFER, currency=credit.currency, reserved_delta=0,
        related_entry=credit, reference=request.external_reference, actor=actor,
        description="Approved return of unused Treasury prefunding",
    )
    debit = WalletLedgerEntry.objects.create(
        **common, wallet=wallet, available_delta=-request.amount,
        idempotency_key=f"prefunding-unused:{request.pk}:debit",
        metadata={**metadata, "direction": UNUSED_DEBIT},
    )
    refund = WalletLedgerEntry.objects.create(
        **common, wallet=treasury, available_delta=request.amount,
        idempotency_key=f"prefunding-unused:{request.pk}:credit",
        metadata={**metadata, "direction": UNUSED_CREDIT, "operating_debit_id": debit.pk},
    )
    return debit, refund
