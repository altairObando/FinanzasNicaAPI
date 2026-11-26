import logging
from decimal import Decimal, ROUND_HALF_UP

import requests
from ninja import Router
from ninja.pagination import paginate
from ninja.errors import HttpError
from django.utils import timezone
from django.db import DatabaseError, transaction
from django.db.models import Sum
from ..models import Account, AccountMovement, MovementType
from ..permissions import apply_patch, get_or_404, require_team_member, team_ids_for
from ..schemas import (
    AccountIn,
    AccountMovementIn,
    AccountMovementOut,
    AccountMovementUpdate,
    AccountOut,
    AccountUpdate,
    AccountSummary,
    ExchangeRate,
    AccountTransfer,
    AccountTransferOut,
)

router = Router(tags=["Accounts"])
movements_router = Router(tags=["Account movements"])
logger = logging.getLogger(__name__)


def _accounts(user):
    return Account.objects.filter(team_id__in=team_ids_for(user))


def _movements(user):
    return AccountMovement.objects.filter(account__team_id__in=team_ids_for(user))


@router.get("/", response=list[AccountOut])
@paginate
def list_accounts(request, team_id: int | None = None):
    qs = _accounts(request.auth)
    if team_id is not None:
        require_team_member(request.auth, team_id)
        qs = qs.filter(team_id=team_id)
    return qs

@router.get('/summary', response=list[AccountSummary])
def account_summary(request, team_id: int | None = None):
    qs = _accounts(request.auth)
    if team_id is not None:
        qs = qs.filter(team_id=team_id)
    summary = qs.annotate(total=Sum('movements__amount', default=0))

    return summary


def _fetch_exchange_rates():
    url = 'https://api.frankfurter.dev/v2/rates?base=nio'
    try:
        response = requests.get(url=url, timeout=10)
        response.raise_for_status()
        return response.json()
    except requests.exceptions.HTTPError as err:
        raise HttpError(err.response.status_code, "El servicio rechazó la petición")
    except requests.exceptions.RequestException:
        raise HttpError(503, "Error de comunicación con el servicio externo")


def _exchange_rates_map():
    """Devuelve {quote: rate} con NIO (base) implícito = 1."""
    rates = _fetch_exchange_rates()
    result = {}
    for item in rates:
        quote = item.get("quote")
        rate = item.get("rate")
        if quote and rate is not None:
            try:
                result[quote] = Decimal(str(rate))
            except (ValueError, TypeError):
                continue
    result["NIO"] = Decimal("1")
    return result


def _convert(amount: Decimal, from_currency: str, to_currency: str, rates: dict[str, Decimal]) -> Decimal:
    if from_currency == to_currency:
        return amount
    from_rate = rates.get(from_currency)
    to_rate = rates.get(to_currency)
    if from_rate is None or to_rate is None:
        raise HttpError(400, f"No hay tasa de cambio disponible para {from_currency} -> {to_currency}")
    # rate = cantidad de `quote` por 1 NIO: monto -> NIO -> moneda destino
    in_nio = amount / from_rate
    return in_nio * to_rate


@router.get('/exchange_rate', response=list[ExchangeRate])
def exchange_rate(request):
    allowed_rates = ['USD', 'EUR', 'TWD', 'TND']
    rates = _fetch_exchange_rates()
    return [r for r in rates if r.get('quote') in allowed_rates]

@router.post("/", response={201: AccountOut})
def create_account(request, payload: AccountIn):
    require_team_member(request.auth, payload.team_id)
    try:
        with transaction.atomic():
            new_account = Account.objects.create(
                **payload.model_dump(),
                created_by=request.auth,
            )
            if new_account.opening_price != 0:
                AccountMovement.objects.create(
                    account=new_account,
                    amount=new_account.opening_price,
                    reference="Opening Balance",
                    tx_date=timezone.now(),
                    mov_type=MovementType.TX,
                    created_by=request.auth,
                )
    except DatabaseError:
        logger.exception(
            "No se pudo crear la cuenta %s para el usuario %s",
            payload.name,
            request.auth.pk,
        )
        raise HttpError(500, "No se pudo crear la cuenta")

    return 201, new_account


@router.get("/{id}", response=AccountOut)
def get_account(request, id: int):
    return get_or_404(_accounts(request.auth), id)


@router.patch("/{id}", response=AccountOut)
def update_account(request, id: int, payload: AccountUpdate):
    account = get_or_404(_accounts(request.auth), id)
    return apply_patch(account, payload)


@router.delete("/{id}", response={204: None})
def delete_account(request, id: int):
    account = get_or_404(_accounts(request.auth), id)
    account.delete()
    return 204, None


@router.post("/transfer", response={202: AccountTransferOut})
def transfer(request, payload: AccountTransfer):
    if payload.amount <= 0:
        raise HttpError(400, "El monto debe ser mayor a cero")
    if payload.origin_id == payload.destination_id:
        raise HttpError(400, "No se puede transferir a la misma cuenta")

    # Resolución inicial de cuentas (valida existencia y membresía del equipo).
    accounts = _accounts(request.auth)
    origen = get_or_404(accounts, payload.origin_id, "Cuenta origen no disponible")
    destino = get_or_404(accounts, payload.destination_id, "Cuenta destino no disponible")

    requested_amount = payload.amount
    origin_debit = payload.amount
    if origen.currency != destino.currency:
        rates = _exchange_rates_map()
        # Monto convertido exacto, redondeado a la moneda de destino.
        requested_amount = _convert(
            payload.amount, origen.currency, destino.currency, rates
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if requested_amount <= 0:
            raise HttpError(400, "El monto es demasiado pequeño para la conversión")
        # El cargo origen se deriva del crédito ya redondeado para no generar
        # sobrante/faltante por la diferencia de redondeo entre monedas.
        origin_debit = _convert(
            requested_amount, destino.currency, origen.currency, rates
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    try:
        with transaction.atomic():
            # Re-bloqueo para integridad del balance al escribir.
            try:
                origen = Account.objects.select_for_update().get(
                    pk=payload.origin_id,
                    team_id__in=team_ids_for(request.auth),
                )
                destino = Account.objects.select_for_update().get(
                    pk=payload.destination_id,
                    team_id__in=team_ids_for(request.auth),
                )
            except Account.DoesNotExist:
                raise HttpError(404, "Cuenta no disponible")

            if origen.balance() < origin_debit:
                raise HttpError(400, "No cuenta con suficientes fondos")

            fecha = timezone.now()
            # Abono (recibe) en la cuenta destino.
            AccountMovement.objects.create(
                account=destino,
                amount=requested_amount,
                reference=payload.reference,
                tx_date=fecha,
                mov_type=MovementType.TX,
                created_by=request.auth,
            )
            # Cargo (entrega) en la cuenta origen.
            AccountMovement.objects.create(
                account=origen,
                amount=-origin_debit,
                reference=payload.reference,
                tx_date=fecha,
                mov_type=MovementType.TX,
                created_by=request.auth,
            )
    except HttpError:
        raise
    except DatabaseError:
        logger.exception(
            "No se pudo realizar la transferencia %s -> %s del usuario %s",
            payload.origin_id,
            payload.destination_id,
            request.auth.pk,
        )
        raise HttpError(500, "No se pudo realizar la transferencia")

    return 202, {
        "origin_id": origen.pk,
        "destination_id": destino.pk,
        "amount": origin_debit,
        "destination_amount": requested_amount,
        "reference": payload.reference,
        "tx_date": fecha,
        "origin_balance": origen.balance(),
        "destination_balance": destino.balance(),
    }



@movements_router.get("/", response=list[AccountMovementOut])
@paginate
def list_movements(request, account_id: int | None = None):
    qs = _movements(request.auth)
    if account_id is not None:
        get_or_404(_accounts(request.auth), account_id)
        qs = qs.filter(account_id=account_id)
    return qs


@movements_router.post("/", response={201: AccountMovementOut})
def create_movement(request, payload: AccountMovementIn):
    get_or_404(_accounts(request.auth), payload.account_id)
    return 201, AccountMovement.objects.create(**payload.model_dump(), created_by=request.auth)


@movements_router.get("/{id}", response=AccountMovementOut)
def get_movement(request, id: int):
    return get_or_404(_movements(request.auth), id)


@movements_router.patch("/{id}", response=AccountMovementOut)
def update_movement(request, id: int, payload: AccountMovementUpdate):
    movement = get_or_404(_movements(request.auth), id)
    return apply_patch(movement, payload)


@movements_router.delete("/{id}", response={204: None})
def delete_movement(request, id: int):
    movement = get_or_404(_movements(request.auth), id)
    movement.delete()
    return 204, None
