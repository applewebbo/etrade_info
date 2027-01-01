import json
import os
import re
import tempfile
import uuid
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from django.db import models
from django.utils import timezone
from nanodjango import Django

_db_path = Path(os.environ.get("ETRADE_DATA_DIR", ".")) / "db.sqlite3"

app = Django(
    DATABASES={
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": str(_db_path),
        }
    },
    SECRET_KEY=os.environ.get("ETRADE_SECRET_KEY", "local-dev-only-not-for-production"),  # nosec B106
    ALLOWED_HOSTS=["localhost", "127.0.0.1"],
    LANGUAGE_CODE="it",
    USE_L10N=True,
    USE_THOUSAND_SEPARATOR=True,
    TIME_ZONE="Europe/Rome",
    USE_TZ=True,
    INSTALLED_APPS=[
        "django.contrib.contenttypes",
        "django.contrib.auth",
        "django.contrib.staticfiles",
        "django_tailwind_cli",
    ],
    STATIC_URL="/static/",
    STATICFILES_DIRS=["static"],
    # No collectstatic step anywhere (app is distributed as a run-in-place zip),
    # so the default whitenoise manifest storage can't resolve {% static %} lookups.
    STORAGES={
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    },
    TAILWIND_CLI_SRC_CSS="frontend/source.css",
    TAILWIND_CLI_USE_DAISY_UI=True,
    TEMPLATES=[
        {
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "DIRS": ["templates"],
            "APP_DIRS": True,
            "OPTIONS": {
                "context_processors": [
                    "django.template.context_processors.request",
                    "releases.current_version",
                    "updater.update_status",
                ]
            },
        }
    ],
)


class Lot(models.Model):
    ESPP = "ESPP"
    RSU = "RSU"
    LONG_TERM = "Long Term"
    SHORT_TERM = "Short Term"

    symbol = models.CharField(max_length=10)
    plan_type = models.CharField(max_length=10, choices=[(ESPP, "ESPP"), (RSU, "RSU")])
    date_acquired = models.DateField()
    grant_date = models.DateField(null=True, blank=True)
    sellable_qty = models.DecimalField(max_digits=10, decimal_places=4)
    cost_basis = models.DecimalField(max_digits=10, decimal_places=5)
    tax_status = models.CharField(
        max_length=20, choices=[(LONG_TERM, "Long Term"), (SHORT_TERM, "Short Term")]
    )

    @property
    def period_label(self):
        return _holding_period_label(self.date_acquired, timezone.localdate())

    class Meta:
        ordering = ["date_acquired"]

    def __str__(self):
        return f"{self.symbol} {self.plan_type} {self.date_acquired}"


class Sale(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    sale_date = models.DateField(default=timezone.localdate)
    sale_price_usd = models.DecimalField(max_digits=10, decimal_places=5)
    eur_usd_rate = models.DecimalField(max_digits=10, decimal_places=6)
    gross_proceeds_usd = models.DecimalField(max_digits=14, decimal_places=5)
    net_gain_usd = models.DecimalField(max_digits=14, decimal_places=5)
    tax_usd = models.DecimalField(max_digits=14, decimal_places=5)
    order_number = models.CharField(max_length=20, null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def gross_proceeds_eur(self):
        return self.gross_proceeds_usd / self.eur_usd_rate

    @property
    def tax_eur(self):
        return self.tax_usd / self.eur_usd_rate

    @property
    def net_gain_eur(self):
        return self.net_gain_usd / self.eur_usd_rate

    @property
    def cost_basis_eur(self):
        return self.gross_proceeds_eur - self.net_gain_eur

    @property
    def total_qty(self):
        return sum(sl.qty_sold for sl in self.lots.all())


class SaleLot(models.Model):
    sale = models.ForeignKey(Sale, on_delete=models.CASCADE, related_name="lots")
    original_lot_id = models.IntegerField(null=True, blank=True)
    symbol = models.CharField(max_length=10)
    plan_type = models.CharField(max_length=10)
    date_acquired = models.DateField()
    grant_date = models.DateField(null=True, blank=True)
    qty_sold = models.DecimalField(max_digits=10, decimal_places=4)
    cost_basis = models.DecimalField(max_digits=10, decimal_places=5)
    tax_status = models.CharField(max_length=20)
    gain_usd = models.DecimalField(max_digits=14, decimal_places=5)

    class Meta:
        ordering = ["date_acquired"]


# ── import logic ─────────────────────────────────────────────────────────────


def import_lots(lot_data: list[dict], mode: str = "overwrite") -> int:
    """Import lots from parsed data. Returns number of lots created (or updated)."""
    if mode == "overwrite":
        Lot.objects.all().delete()
        for data in lot_data:
            Lot.objects.create(**data)
        return len(lot_data)

    if mode == "update_grant":
        return _update_grant_dates(lot_data)

    created = 0
    for data in lot_data:
        key = {
            "symbol": data["symbol"],
            "plan_type": data["plan_type"],
            "date_acquired": data["date_acquired"],
        }
        matches = list(Lot.objects.filter(**key))
        if not matches:
            Lot.objects.create(
                **key,
                cost_basis=data["cost_basis"],
                sellable_qty=data["sellable_qty"],
                tax_status=data["tax_status"],
                grant_date=data.get("grant_date"),
            )
            created += 1
            continue
        if len(matches) == 1 and matches[0].cost_basis != data["cost_basis"]:
            matches[0].cost_basis = data["cost_basis"]
            matches[0].save()
    return created


def _update_grant_dates(lot_data: list[dict]) -> int:
    """Non-destructively fill grant_date on existing lots and sold lots.

    Matches rows by symbol+plan_type+date_acquired+cost_basis and sets grant_date
    only where still empty, preserving sellable_qty and all other data. Grant dates
    are also propagated from partially-sold lots to their historical SaleLot records.
    """
    updated = 0
    for data in lot_data:
        grant_date = data.get("grant_date")
        if grant_date is None:
            continue
        key = {
            "symbol": data["symbol"],
            "plan_type": data["plan_type"],
            "date_acquired": data["date_acquired"],
            "cost_basis": data["cost_basis"],
        }
        updated += Lot.objects.filter(**key, grant_date__isnull=True).update(grant_date=grant_date)
        SaleLot.objects.filter(**key, grant_date__isnull=True).update(grant_date=grant_date)

    for lot in Lot.objects.exclude(grant_date__isnull=True):
        SaleLot.objects.filter(original_lot_id=lot.pk, grant_date__isnull=True).update(
            grant_date=lot.grant_date
        )
    return updated


# ── backup / restore ─────────────────────────────────────────────────────────

BACKUP_VERSION = 1


class BackupError(ValueError):
    """Raised when a backup file cannot be restored."""


def _lot_to_dict(lot: "Lot") -> dict:
    return {
        "symbol": lot.symbol,
        "plan_type": lot.plan_type,
        "date_acquired": lot.date_acquired.isoformat(),
        "grant_date": lot.grant_date.isoformat() if lot.grant_date else None,
        "sellable_qty": str(lot.sellable_qty),
        "cost_basis": str(lot.cost_basis),
        "tax_status": lot.tax_status,
    }


def _sale_to_dict(sale: "Sale") -> dict:
    return {
        "created_at": sale.created_at.isoformat(),
        "sale_date": sale.sale_date.isoformat(),
        "sale_price_usd": str(sale.sale_price_usd),
        "eur_usd_rate": str(sale.eur_usd_rate),
        "gross_proceeds_usd": str(sale.gross_proceeds_usd),
        "net_gain_usd": str(sale.net_gain_usd),
        "tax_usd": str(sale.tax_usd),
        "deleted_at": sale.deleted_at.isoformat() if sale.deleted_at else None,
        "lots": [
            {
                "original_lot_id": sl.original_lot_id,
                "symbol": sl.symbol,
                "plan_type": sl.plan_type,
                "date_acquired": sl.date_acquired.isoformat(),
                "grant_date": sl.grant_date.isoformat() if sl.grant_date else None,
                "qty_sold": str(sl.qty_sold),
                "cost_basis": str(sl.cost_basis),
                "tax_status": sl.tax_status,
                "gain_usd": str(sl.gain_usd),
            }
            for sl in sale.lots.all()
        ],
    }


def export_backup() -> dict:
    """Serialise the whole portfolio and sales history into a plain dict."""
    return {
        "version": BACKUP_VERSION,
        "exported_at": timezone.now().isoformat(),
        "lots": [_lot_to_dict(lot) for lot in Lot.objects.all()],
        "sales": [_sale_to_dict(sale) for sale in Sale.objects.all()],
    }


def _opt_date(value: str | None) -> "date | None":
    return date.fromisoformat(value) if value else None


def restore_backup(data: dict) -> None:
    """Replace all portfolio and sales data with the contents of a backup dict."""
    if not isinstance(data, dict) or data.get("version") != BACKUP_VERSION:
        raise BackupError("File di backup non valido o versione non supportata.")

    Lot.objects.all().delete()
    Sale.objects.all().delete()

    for lot in data.get("lots", []):
        Lot.objects.create(
            symbol=lot["symbol"],
            plan_type=lot["plan_type"],
            date_acquired=date.fromisoformat(lot["date_acquired"]),
            grant_date=_opt_date(lot.get("grant_date")),
            sellable_qty=Decimal(lot["sellable_qty"]),
            cost_basis=Decimal(lot["cost_basis"]),
            tax_status=lot["tax_status"],
        )

    for sale_data in data.get("sales", []):
        created_at = datetime.fromisoformat(sale_data["created_at"])
        sale = Sale.objects.create(
            sale_date=_opt_date(sale_data.get("sale_date")) or created_at.date(),
            sale_price_usd=Decimal(sale_data["sale_price_usd"]),
            eur_usd_rate=Decimal(sale_data["eur_usd_rate"]),
            gross_proceeds_usd=Decimal(sale_data["gross_proceeds_usd"]),
            net_gain_usd=Decimal(sale_data["net_gain_usd"]),
            tax_usd=Decimal(sale_data["tax_usd"]),
        )
        # created_at uses auto_now_add, so it must be restored via update().
        deleted_at = sale_data.get("deleted_at")
        Sale.objects.filter(pk=sale.pk).update(
            created_at=created_at,
            deleted_at=datetime.fromisoformat(deleted_at) if deleted_at else None,
        )
        for sl in sale_data.get("lots", []):
            SaleLot.objects.create(
                sale=sale,
                original_lot_id=sl["original_lot_id"],
                symbol=sl["symbol"],
                plan_type=sl["plan_type"],
                date_acquired=date.fromisoformat(sl["date_acquired"]),
                grant_date=_opt_date(sl.get("grant_date")),
                qty_sold=Decimal(sl["qty_sold"]),
                cost_basis=Decimal(sl["cost_basis"]),
                tax_status=sl["tax_status"],
                gain_usd=Decimal(sl["gain_usd"]),
            )


# ── helpers ──────────────────────────────────────────────────────────────────


def _parse_sale_date(raw: str | None) -> date:
    if raw:
        try:
            return date.fromisoformat(raw)
        except ValueError:
            pass
    return timezone.localdate()


def _resolve_sale_rate(sale_date: date) -> "Decimal | None":
    """USD per 1 EUR, matching Sale's division-based EUR conversion.

    Live rate (prices.get_eur_usd_rate, from the "EURUSD=X" ticker) is already
    USD per 1 EUR. Banca d'Italia's historical rate is the reciprocal
    convention (EUR per 1 USD — "Quantita' di valuta estera per 1 Dollaro",
    confirmed against the live API), so it must be inverted before it can be
    used the same way.
    """
    from bdi_rates import get_bdi_eur_usd_rate
    from prices import get_eur_usd_rate

    if sale_date >= timezone.localdate():
        return get_eur_usd_rate()
    bdi_rate = get_bdi_eur_usd_rate(sale_date)
    return Decimal("1") / bdi_rate if bdi_rate else None


def _lot_match_key(obj) -> dict:
    """Key used to re-find a live Lot matching a SaleLot/tranche snapshot.

    Not pk-based: a full-sale deletion recreates the Lot with a new pk, and an
    "overwrite" Sellable re-import rebuilds every Lot from scratch, so a stored
    original_lot_id can go stale. Matching on these attributes instead keeps
    reversing/re-applying a sale correct across either kind of churn.
    """
    return {
        "symbol": obj.symbol,
        "plan_type": obj.plan_type,
        "date_acquired": obj.date_acquired,
        "cost_basis": obj.cost_basis,
    }


def _restore_sale_to_portfolio(sale: "Sale") -> None:
    """Put a sale's quantities back into the portfolio (reverses its effect)."""
    for slot in sale.lots.all():
        if slot.original_lot_id is None:
            continue
        lot = Lot.objects.filter(**_lot_match_key(slot)).first()
        if lot:
            lot.sellable_qty += slot.qty_sold
            lot.save()
        else:
            Lot.objects.create(
                **_lot_match_key(slot),
                sellable_qty=slot.qty_sold,
                grant_date=slot.grant_date,
                tax_status=slot.tax_status,
            )


def _apply_sale_to_portfolio(sale: "Sale") -> None:
    """Subtract a sale's quantities from the portfolio (re-applies its effect)."""
    for slot in sale.lots.all():
        if slot.original_lot_id is None:
            continue
        lot = Lot.objects.filter(**_lot_match_key(slot)).first()
        if not lot:
            continue
        if slot.qty_sold >= lot.sellable_qty:
            lot.delete()
        else:
            lot.sellable_qty -= slot.qty_sold
            lot.save()


def _purge_old_deletions(keep: int = 5) -> None:
    """Permanently remove soft-deleted sales beyond the most recent `keep`."""
    stale_ids = list(
        Sale.objects.filter(deleted_at__isnull=False)
        .order_by("-deleted_at")
        .values_list("pk", flat=True)[keep:]
    )
    if stale_ids:
        Sale.objects.filter(pk__in=stale_ids).delete()


def _execute_sale(
    selected: list, sale_price: Decimal, eur_usd: Decimal, sale_date: date | None = None
) -> "dict | None":
    from tax_engine import calculate_sale_result

    if not selected:
        return None

    result = calculate_sale_result(selected, sale_price, eur_usd)
    sale = Sale.objects.create(
        sale_date=sale_date or timezone.localdate(),
        sale_price_usd=sale_price,
        eur_usd_rate=eur_usd,
        gross_proceeds_usd=result["gross_proceeds_usd"],
        net_gain_usd=result["net_gain_usd"],
        tax_usd=result["tax_usd"],
    )
    updated_lots = []
    deleted_lot_pks = []
    for entry in result["per_lot"]:
        lot = entry["lot"]
        SaleLot.objects.create(
            sale=sale,
            original_lot_id=lot.pk,
            symbol=lot.symbol,
            plan_type=lot.plan_type,
            date_acquired=lot.date_acquired,
            grant_date=lot.grant_date,
            qty_sold=entry["qty"],
            cost_basis=lot.cost_basis,
            tax_status=lot.tax_status,
            gain_usd=entry["gain_usd"],
        )
        if entry["qty"] >= lot.sellable_qty:
            deleted_lot_pks.append(lot.pk)
            lot.delete()
        else:
            lot.sellable_qty -= entry["qty"]
            lot.save()
            updated_lots.append(lot)
    return {"sale": sale, "updated_lots": updated_lots, "deleted_lot_pks": deleted_lot_pks}


def import_gains_losses(
    orders: list[dict],
    mode: str,
    year: int,
    update_portfolio: bool = True,
    unmatched_warnings: "list | None" = None,
) -> int:
    """Batch-record historical sales from a parsed Gains & Losses export.

    Scoped to a single reference tax `year`. In "overwrite" mode, replaces all
    previously-imported (order_number-tagged) Sale/SaleLot records for that
    year, leaving manually-recorded sales untouched. In "incremental" mode,
    skips orders whose order_number is already recorded. Both modes are
    idempotent: re-running the same (or an extended) import yields the same
    end state.

    When `update_portfolio` is True and `year` is the current, in-progress
    year, each tranche is matched to a live Lot (by symbol/plan_type/
    date_acquired/cost_basis) and reduced/deleted exactly like a manually
    recorded sale. An unmatched tranche is left alone (best-effort) and, if
    `unmatched_warnings` is given, appended to it so the caller can surface a
    "portfolio may be out of sync" notice to the user.
    Past years never touch Lot.sellable_qty, regardless of the flag, since
    they aren't reconciled against a live portfolio snapshot here.
    """
    from tax_engine import calculate_sale_result

    current_year = timezone.localdate().year
    mutate_portfolio = update_portfolio and year == current_year

    orders = [o for o in orders if o["sale_date"].year == year]

    if mode == "overwrite":
        stale = Sale.objects.filter(sale_date__year=year, order_number__isnull=False)
        for sale in stale.filter(deleted_at__isnull=True):
            _restore_sale_to_portfolio(sale)
        stale.delete()
    else:
        existing = set(
            Sale.objects.filter(order_number__isnull=False).values_list("order_number", flat=True)
        )
        orders = [o for o in orders if o["order_number"] not in existing]

    created = 0
    for order in orders:
        eur_usd = _resolve_sale_rate(order["sale_date"])
        if eur_usd is None:
            continue

        lots_with_qty = [(SimpleNamespace(**t), t["qty"]) for t in order["tranches"]]
        result = calculate_sale_result(lots_with_qty, order["sale_price_usd"], eur_usd)
        sale = Sale.objects.create(
            sale_date=order["sale_date"],
            sale_price_usd=order["sale_price_usd"],
            eur_usd_rate=eur_usd,
            gross_proceeds_usd=result["gross_proceeds_usd"],
            net_gain_usd=result["net_gain_usd"],
            tax_usd=result["tax_usd"],
            order_number=order["order_number"],
        )
        for entry in result["per_lot"]:
            tranche = entry["lot"]
            original_lot_id = None
            if mutate_portfolio:
                matched = Lot.objects.filter(**_lot_match_key(tranche)).first()
                if matched:
                    original_lot_id = matched.pk
                    if entry["qty"] >= matched.sellable_qty:
                        matched.delete()
                    else:
                        matched.sellable_qty -= entry["qty"]
                        matched.save()
                elif unmatched_warnings is not None:
                    unmatched_warnings.append(
                        {
                            "symbol": tranche.symbol,
                            "plan_type": tranche.plan_type,
                            "date_acquired": tranche.date_acquired,
                            "qty": entry["qty"],
                        }
                    )
            SaleLot.objects.create(
                sale=sale,
                original_lot_id=original_lot_id,
                symbol=tranche.symbol,
                plan_type=tranche.plan_type,
                date_acquired=tranche.date_acquired,
                grant_date=tranche.grant_date,
                qty_sold=entry["qty"],
                cost_basis=tranche.cost_basis,
                tax_status=tranche.tax_status,
                gain_usd=entry["gain_usd"],
            )
        created += 1
    return created


def _holding_period_label(date_acquired: date, today: date) -> str:
    """ "Periodo" shown on the dashboard: computed from today's date against a
    3-year holding threshold, rather than trusting E*TRADE's own Long/Short
    classification (which uses the US 1-year rule and is fixed at export
    time, not updated as positions age)."""
    try:
        threshold = date_acquired.replace(year=date_acquired.year + 3)
    except ValueError:
        # date_acquired is Feb 29 and date_acquired.year + 3 isn't a leap year
        threshold = date_acquired.replace(year=date_acquired.year + 3, day=28)
    return "Long Term" if today >= threshold else "Short Term"


def _portfolio_context():
    from prices import get_eur_usd_rate, get_price_direction, get_stock_price_usd, is_price_stale
    from tax_engine import calculate_sale_result

    lots = list(Lot.objects.all())
    price_usd = get_stock_price_usd()
    eur_usd = get_eur_usd_rate()
    prices_stale = is_price_stale("AAPL") or is_price_stale("EURUSD=X")
    prices_unavailable = price_usd is None or eur_usd is None

    if prices_unavailable:
        return {
            "has_lots": bool(lots),
            "prices_unavailable": True,
            "prices_stale": False,
            "price_direction": "neutral",
            "last_updated": timezone.localtime().strftime("%H:%M:%S"),
        }

    price_eur = price_usd / eur_usd
    rows = []
    total_value_usd = Decimal("0")
    total_tax_usd = Decimal("0")

    for lot in lots:
        value_usd = price_usd * lot.sellable_qty
        result = calculate_sale_result([(lot, lot.sellable_qty)], price_usd, eur_usd)
        gain_usd = result["net_gain_usd"]
        tax_usd = result["tax_usd"]
        gain_pct = (
            (gain_usd / result["total_cost_basis_usd"] * 100)
            if result["total_cost_basis_usd"]
            else Decimal("0")
        )
        rows.append(
            {
                "lot": lot,
                "value_usd": value_usd,
                "value_eur": value_usd / eur_usd,
                "gain_usd": gain_usd,
                "gain_eur": gain_usd / eur_usd,
                "gain_pct": gain_pct,
                "tax_usd": tax_usd,
                "tax_eur": tax_usd / eur_usd,
            }
        )
        total_value_usd += value_usd
        total_tax_usd += tax_usd

    # Summaries by plan type
    def _summary(plan):
        subset = [r for r in rows if r["lot"].plan_type == plan]
        return {
            "qty": sum(r["lot"].sellable_qty for r in subset),
            "value_eur": sum(r["value_eur"] for r in subset),
            "tax_eur": sum(r["tax_eur"] for r in subset),
        }

    return {
        "price_usd": price_usd,
        "price_eur": price_eur,
        "eur_usd": eur_usd,
        "total_value_usd": total_value_usd,
        "total_value_eur": total_value_usd / eur_usd,
        "total_tax_usd": total_tax_usd,
        "total_tax_eur": total_tax_usd / eur_usd,
        "rows": rows,
        "espp": _summary("ESPP"),
        "rsu": _summary("RSU"),
        "has_lots": bool(lots),
        "prices_stale": prices_stale,
        "prices_unavailable": False,
        "price_direction": get_price_direction("AAPL"),
        "last_updated": timezone.localtime().strftime("%H:%M:%S"),
    }


# ── views ─────────────────────────────────────────────────────────────────────


def _sale_year_options() -> list[int]:
    # .distinct() alone isn't enough here: Sale's default ordering (-created_at)
    # drags created_at into the implicit ORDER BY, which defeats DISTINCT on
    # sale_date__year alone — dedupe in Python instead.
    years = Sale.objects.filter(deleted_at__isnull=True).values_list("sale_date__year", flat=True)
    return sorted(set(years), reverse=True)


def _group_sales_by_date(sales) -> list[dict]:
    """Group Sale records by sale_date into summary dicts for dashboard cards."""
    groups: dict[date, list] = {}
    for sale in sales:
        groups.setdefault(sale.sale_date, []).append(sale)

    result = []
    for sale_date, day_sales in groups.items():
        lots = [sl for s in day_sales for sl in s.lots.all()]
        prices_usd = list(dict.fromkeys(s.sale_price_usd for s in day_sales))
        result.append(
            {
                "sale_date": sale_date,
                "sales": day_sales,
                "sale_count": len(day_sales),
                "single_sale": day_sales[0] if len(day_sales) == 1 else None,
                "prices_usd": prices_usd,
                "gross_proceeds_usd": sum((s.gross_proceeds_usd for s in day_sales), Decimal("0")),
                "gross_proceeds_eur": sum((s.gross_proceeds_eur for s in day_sales), Decimal("0")),
                "tax_usd": sum((s.tax_usd for s in day_sales), Decimal("0")),
                "tax_eur": sum((s.tax_eur for s in day_sales), Decimal("0")),
                "lots_count": len(lots),
                "total_qty": sum((sl.qty_sold for sl in lots), Decimal("0")),
                "has_order_number": any(s.order_number for s in day_sales),
            }
        )
    return result


@app.route("/")
def dashboard(request):
    from django.shortcuts import render

    has_lots = Lot.objects.exists()
    sale_years = _sale_year_options()
    current_year = timezone.localdate().year
    default_year = sale_years[0] if sale_years else current_year
    year = _parse_tax_year(request.GET.get("year"), sale_years or [default_year], default_year)
    sales = (
        Sale.objects.filter(deleted_at__isnull=True, sale_date__year=year)
        .prefetch_related("lots")
        .order_by("sale_date", "id")
    )
    ctx = {
        "has_lots": has_lots,
        "sales": _group_sales_by_date(sales),
        "sale_years": sale_years,
        "sale_year": year,
        "current_year": current_year,
    }
    return render(request, "dashboard.html", ctx)


@app.route("/portfolio/")
def portfolio_fragment(request):
    """HTMX partial: live-priced KPI stats + lots table, loaded after the page
    shell paints so the slow yfinance round-trip doesn't block first render."""
    from django.shortcuts import render

    ctx = _portfolio_context()
    return render(request, "partials/portfolio_body.html", ctx)


@app.route("/prices/")
def prices_fragment(request):
    """HTMX partial: refreshes the price header every 60s."""
    from django.db.models import Sum
    from django.shortcuts import render

    from prices import get_eur_usd_rate, get_price_direction, get_stock_price_usd, is_price_stale

    price_usd = get_stock_price_usd()
    eur_usd = get_eur_usd_rate()
    prices_stale = is_price_stale("AAPL") or is_price_stale("EURUSD=X")
    prices_unavailable = price_usd is None or eur_usd is None

    qty_by_plan = {
        row["plan_type"]: row["qty"] or Decimal("0")
        for row in Lot.objects.values("plan_type").annotate(qty=Sum("sellable_qty"))
    }
    espp_qty = qty_by_plan.get(Lot.ESPP, Decimal("0"))
    rsu_qty = qty_by_plan.get(Lot.RSU, Decimal("0"))

    ctx = {
        "prices_stale": prices_stale,
        "prices_unavailable": prices_unavailable,
        "price_direction": get_price_direction("AAPL"),
        "last_updated": timezone.localtime().strftime("%H:%M:%S"),
        "espp_qty": espp_qty,
        "rsu_qty": rsu_qty,
        "total_qty": espp_qty + rsu_qty,
    }
    if not prices_unavailable:
        ctx.update({"price_usd": price_usd, "price_eur": price_usd / eur_usd, "eur_usd": eur_usd})
    return render(request, "partials/price_header.html", ctx)


def _save_upload_to_tmp(f) -> str:
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp:
        for chunk in f.chunks():
            tmp.write(chunk)
        return tmp.name


_SELLABLE_COLS = {
    "Record Type",
    "Symbol",
    "Plan Type",
    "Date Acquired",
    "Sellable Qty.",
    "Est. Cost Basis (per share):",
}
_GL_COLS = {
    "Record Type",
    "Order Number",
    "Date Sold",
    "Quantity",
    "Total Proceeds",
    "Adjusted Cost Basis Per Share",
    "Capital Gains Status",
}
_IMPORT_ERROR_MSG = (
    "Formato non riconosciuto: carica un file E*TRADE 'Sellable' o 'Gains & Losses'."
)


def _detect_and_parse_xlsx(file_path: str | Path) -> tuple[str, list[dict]]:
    import openpyxl

    from gl_parser import parse_gains_losses_xlsx
    from xlsx_parser import parse_sellable_xlsx

    try:
        wb = openpyxl.load_workbook(str(file_path), read_only=True, data_only=True)
    except Exception as exc:
        raise ValueError(_IMPORT_ERROR_MSG) from exc

    try:
        sheets = set(wb.sheetnames)
        if "Sellable" in sheets:
            headers = set(
                next(wb["Sellable"].iter_rows(min_row=1, max_row=1, values_only=True), ())
            )
            if _SELLABLE_COLS.issubset(headers):
                return "sellable", parse_sellable_xlsx(file_path)
        if "G&L_Expanded" in sheets:
            headers = set(
                next(wb["G&L_Expanded"].iter_rows(min_row=1, max_row=1, values_only=True), ())
            )
            if _GL_COLS.issubset(headers):
                return "gains_losses", parse_gains_losses_xlsx(file_path)
    finally:
        wb.close()

    raise ValueError(_IMPORT_ERROR_MSG)


def _preview_import_context(file_type: str, parsed: list[dict], filename: str, token: str) -> dict:
    ctx = {
        "file_type": file_type,
        "filename": filename,
        "import_token": token,
        "current_year": timezone.localdate().year,
    }
    if file_type == "sellable":
        new_lots = 0
        cost_updated = 0
        for data in parsed:
            matches = list(
                Lot.objects.filter(
                    symbol=data["symbol"],
                    plan_type=data["plan_type"],
                    date_acquired=data["date_acquired"],
                )
            )
            if not matches:
                new_lots += 1
            elif len(matches) == 1 and matches[0].cost_basis != data["cost_basis"]:
                cost_updated += 1
        ctx.update(
            {
                "total_lots": len(parsed),
                "total_qty": sum((d["sellable_qty"] for d in parsed), Decimal("0")),
                "espp_count": sum(1 for d in parsed if d["plan_type"] == Lot.ESPP),
                "rsu_count": sum(1 for d in parsed if d["plan_type"] == Lot.RSU),
                "existing_count": Lot.objects.count(),
                "new_lots": new_lots,
                "cost_updated": cost_updated,
            }
        )
        return ctx

    gl_years = _gl_year_options()
    detected_years = sorted({o["sale_date"].year for o in parsed}, reverse=True)
    default_year = (
        detected_years[0]
        if detected_years and detected_years[0] in gl_years
        else _gl_default_year()
    )
    orders_in_year = [o for o in parsed if o["sale_date"].year == default_year]
    existing_orders = set(
        Sale.objects.filter(order_number__isnull=False).values_list("order_number", flat=True)
    )
    ctx.update(
        {
            "gl_years": gl_years,
            "gl_default_year": default_year,
            "total_orders": len(orders_in_year),
            "total_qty": sum(
                (t["qty"] for o in orders_in_year for t in o["tranches"]), Decimal("0")
            ),
            "existing_orders": Sale.objects.filter(
                sale_date__year=default_year, order_number__isnull=False, deleted_at__isnull=True
            ).count(),
            "new_orders": sum(
                1 for o in orders_in_year if o["order_number"] not in existing_orders
            ),
        }
    )
    return ctx


def _import_token_path(token: str) -> Path | None:
    if not re.fullmatch(r"[0-9a-f]{32}", token or ""):
        return None
    path = Path(tempfile.gettempdir()) / f"etrade_import_{token}.xlsx"
    return path if path.exists() else None


def _run_sellable_import(file_path: str | Path, mode: str) -> str:
    from xlsx_parser import parse_sellable_xlsx

    import_lots(parse_sellable_xlsx(file_path), mode=mode)
    return "/"


def _run_gl_import(file_path: str | Path, post_data) -> str:
    from gl_parser import parse_gains_losses_xlsx

    mode = post_data.get("gl_mode", "overwrite")
    year = _parse_tax_year(post_data.get("year"), _gl_year_options(), _gl_default_year())
    update_portfolio = post_data.get("update_portfolio") == "on"
    unmatched = []
    import_gains_losses(
        parse_gains_losses_xlsx(file_path),
        mode=mode,
        year=year,
        update_portfolio=update_portfolio,
        unmatched_warnings=unmatched,
    )
    redirect_url = f"/tasse/?year={year}"
    if unmatched:
        redirect_url += f"&unmatched={len(unmatched)}"
    return redirect_url


@app.route("/import/preview/")
def import_preview_view(request):
    from django.shortcuts import redirect, render

    if request.method != "POST":
        return redirect("/import/")

    uploaded = request.FILES.get("file")
    if not uploaded:
        return render(
            request,
            "partials/import_preview_modal.html",
            {"error": "Nessun file selezionato."},
        )

    token = uuid.uuid4().hex
    tmp_path = Path(tempfile.gettempdir()) / f"etrade_import_{token}.xlsx"
    with open(tmp_path, "wb") as dst:
        for chunk in uploaded.chunks():
            dst.write(chunk)

    try:
        file_type, parsed = _detect_and_parse_xlsx(tmp_path)
    except ValueError as exc:
        tmp_path.unlink(missing_ok=True)
        return render(
            request,
            "partials/import_preview_modal.html",
            {"error": str(exc), "filename": uploaded.name},
        )

    ctx = _preview_import_context(file_type, parsed, uploaded.name, token)
    return render(request, "partials/import_preview_modal.html", ctx)


@app.route("/import/")
def import_view(request):
    from django.shortcuts import redirect, render

    if request.method == "POST" and request.POST.get("import_token"):
        tmp_path = _import_token_path(request.POST["import_token"])
        if not tmp_path:
            return redirect("/import/")
        file_type = request.POST.get("file_type")
        try:
            if file_type == "sellable":
                return redirect(
                    _run_sellable_import(tmp_path, request.POST.get("mode", "overwrite"))
                )
            if file_type == "gains_losses":
                return redirect(_run_gl_import(tmp_path, request.POST))
        finally:
            tmp_path.unlink(missing_ok=True)

    if request.method == "POST" and request.FILES.get("xlsx"):
        tmp_path = _save_upload_to_tmp(request.FILES["xlsx"])
        return redirect(_run_sellable_import(tmp_path, request.POST.get("mode", "overwrite")))

    if request.method == "POST" and request.FILES.get("gl_xlsx"):
        tmp_path = _save_upload_to_tmp(request.FILES["gl_xlsx"])
        return redirect(_run_gl_import(tmp_path, request.POST))

    return render(
        request,
        "import.html",
        {
            "count": Lot.objects.count(),
            "deleted_sales": Sale.objects.filter(deleted_at__isnull=False).order_by("-deleted_at")[
                :5
            ],
            "gl_years": _gl_year_options(),
            "gl_default_year": _gl_default_year(),
            "current_year": timezone.localdate().year,
        },
    )


@app.route("/simulate/")
def simulate(request):
    from django.shortcuts import render

    from prices import get_eur_usd_rate, get_stock_price_usd, is_price_stale
    from tax_engine import calculate_sale_result

    lots = list(Lot.objects.all())
    plan_groups = [
        ("ESPP", [lot for lot in lots if lot.plan_type == Lot.ESPP], "espp"),
        ("RSU", [lot for lot in lots if lot.plan_type == Lot.RSU], "rsu"),
    ]
    price_usd = get_stock_price_usd()
    eur_usd = get_eur_usd_rate()
    prices_stale = is_price_stale("AAPL") or is_price_stale("EURUSD=X")
    prices_unavailable = price_usd is None or eur_usd is None

    if request.method == "POST":
        default_price = str(price_usd) if price_usd is not None else "0"
        sale_price = Decimal(request.POST.get("sale_price", default_price))
        sale_date = _parse_sale_date(request.POST.get("sale_date"))
        sale_eur_usd = _resolve_sale_rate(sale_date)
        selected = []
        for lot in lots:
            key = f"qty_{lot.pk}"
            raw = request.POST.get(key, "0").strip()
            try:
                qty = Decimal(raw)
            except Exception:
                qty = Decimal("0")
            if qty > 0:
                selected.append((lot, qty))

        rate_unavailable = sale_eur_usd is None
        result = (
            calculate_sale_result(selected, sale_price, sale_eur_usd)
            if selected and not rate_unavailable
            else None
        )
        return render(
            request,
            "partials/sim_result.html",
            {
                "result": result,
                "sale_price": sale_price,
                "sale_price_eur": (sale_price / sale_eur_usd) if sale_eur_usd else None,
                "eur_usd": sale_eur_usd,
                "sale_date": sale_date,
                "rate_unavailable": rate_unavailable,
            },
        )

    price_eur = (price_usd / eur_usd) if not prices_unavailable else None
    return render(
        request,
        "simulate.html",
        {
            "lots": lots,
            "plan_groups": plan_groups,
            "price_usd": price_usd,
            "price_eur": price_eur,
            "eur_usd": eur_usd,
            "sale_date": timezone.localdate(),
            "prices_stale": prices_stale,
            "prices_unavailable": prices_unavailable,
        },
    )


@app.route("/export/")
def export_view(request):
    from django.http import HttpResponse

    payload = json.dumps(export_backup(), indent=2, ensure_ascii=False)
    filename = f"etrade_backup_{timezone.localdate().isoformat()}.json"
    response = HttpResponse(payload, content_type="application/json")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@app.route("/restore/")
def restore_view(request):
    from django.shortcuts import redirect, render

    if request.method == "POST" and request.FILES.get("backup"):
        try:
            data = json.load(request.FILES["backup"])
            restore_backup(data)
        except (json.JSONDecodeError, BackupError, KeyError, TypeError):
            return render(request, "restore_error.html", status=400)
        return redirect("/")

    return redirect("/import/")


@app.route("/reset/")
def reset_view(request):
    from django.http import HttpResponse

    if request.method == "POST":
        Lot.objects.all().delete()
        response = HttpResponse()
        response["HX-Redirect"] = "/"
        return response


@app.route("/sell/")
def sell_view(request):
    from django.shortcuts import redirect, render

    if request.method != "POST":
        return redirect("/simulate/")

    try:
        sale_price = Decimal(request.POST.get("sale_price", "0"))
        eur_usd = Decimal(request.POST.get("eur_usd", "0"))
    except Exception:
        return redirect("/simulate/")

    if sale_price <= 0 or eur_usd <= 0:
        return redirect("/simulate/")

    lots = list(Lot.objects.all())
    selected = []
    for lot in lots:
        raw = request.POST.get(f"qty_{lot.pk}", "0").strip()
        try:
            qty = Decimal(raw)
        except Exception:
            qty = Decimal("0")
        if qty > 0:
            selected.append((lot, qty))

    sale_date = _parse_sale_date(request.POST.get("sale_date"))
    _execute_sale(selected, sale_price, eur_usd, sale_date)

    response = render(request, "partials/sell_success.html", {})
    response["HX-Trigger"] = "saleComplete"
    return response


@app.route("/sell/delete/<int:sale_id>/")
def sale_delete_view(request, sale_id):
    from django.http import HttpResponse
    from django.shortcuts import redirect

    if request.method != "POST":
        return redirect("/")

    sale = Sale.objects.filter(
        pk=sale_id, deleted_at__isnull=True, sale_date__year=timezone.localdate().year
    ).first()
    if sale:
        _restore_sale_to_portfolio(sale)
        sale.deleted_at = timezone.now()
        sale.save()
        _purge_old_deletions()

    response = HttpResponse()
    response["HX-Redirect"] = "/"
    return response


@app.route("/sell/delete-date/<sale_date>/")
def sale_delete_date_view(request, sale_date):
    from django.http import HttpResponse
    from django.shortcuts import redirect

    if request.method != "POST":
        return redirect("/")

    try:
        parsed_date = date.fromisoformat(sale_date)
    except ValueError:
        parsed_date = None

    if parsed_date and parsed_date.year == timezone.localdate().year:
        day_sales = list(Sale.objects.filter(sale_date=parsed_date, deleted_at__isnull=True))
        if day_sales:
            now = timezone.now()
            for sale in day_sales:
                _restore_sale_to_portfolio(sale)
                sale.deleted_at = now
                sale.save()
            _purge_old_deletions()

    response = HttpResponse()
    response["HX-Redirect"] = "/"
    return response


@app.route("/sell/restore/<int:sale_id>/")
def sale_restore_view(request, sale_id):
    from django.http import HttpResponse
    from django.shortcuts import redirect

    if request.method != "POST":
        return redirect("/import/")

    sale = Sale.objects.filter(pk=sale_id, deleted_at__isnull=False).first()
    if sale:
        _apply_sale_to_portfolio(sale)
        sale.deleted_at = None
        sale.save()

    response = HttpResponse()
    response["HX-Redirect"] = "/import/"
    return response


def _tax_year_options(current_year: int) -> list[int]:
    """Contiguous years for which a tax computation can be requested.

    Spans from the earliest year with any Lot or Sale data up to the current,
    still in-progress year (shown as a provisional preview of next year's
    filing, assuming no further buys/sells).
    """
    last_complete_year = current_year - 1
    lot_years = Lot.objects.values_list("date_acquired__year", flat=True)
    sale_years = Sale.objects.filter(deleted_at__isnull=True).values_list(
        "sale_date__year", flat=True
    )
    relevant_years = {y for y in [*lot_years, *sale_years]}
    earliest = min(relevant_years) if relevant_years else last_complete_year
    return list(range(earliest, current_year + 1))


def _parse_tax_year(raw: str | None, available_years: list[int], default: int) -> int:
    try:
        year = int(raw)
    except (TypeError, ValueError):
        return default
    return year if year in available_years else default


def _gl_year_options() -> list[int]:
    """Selectable tax years for the Gains & Losses import, independent of
    existing data (unlike _tax_year_options) since the first-ever import has
    none yet."""
    current_year = timezone.localdate().year
    return list(range(current_year - 6, current_year + 1))


def _gl_default_year() -> int:
    return timezone.localdate().year


@app.route("/tasse/")
def tasse_view(request):
    import calendar
    import datetime

    import yfinance as yf
    from django.shortcuts import render

    from bdi_rates import get_bdi_eur_usd_rate
    from ivafe_engine import calculate_ivafe
    from tax_engine import TAX_RATE

    current_year = datetime.date.today().year
    default_year = current_year - 1
    available_years = _tax_year_options(current_year)
    year = _parse_tax_year(request.GET.get("year"), available_years, default_year)
    try:
        unmatched_count = int(request.GET.get("unmatched", 0))
    except ValueError:
        unmatched_count = 0
    lots = list(Lot.objects.all())

    def _aapl_price(start: datetime.date, end: datetime.date, idx: int) -> Decimal | None:
        try:
            df = yf.download(
                "AAPL",
                start=start.isoformat(),
                end=end.isoformat(),
                auto_adjust=True,
                progress=False,
            )
            if df.empty:
                return None
            return Decimal(str(round(float(df["Close"].iloc[idx].item()), 4)))
        except Exception:
            return None

    is_in_progress_year = year == current_year

    price_start = _aapl_price(datetime.date(year, 1, 1), datetime.date(year, 1, 10), 0)
    rate_start = get_bdi_eur_usd_rate(datetime.date(year, 1, 10))
    if is_in_progress_year:
        from prices import get_eur_usd_rate, get_stock_price_usd

        price_end = get_stock_price_usd()
        live_rate = get_eur_usd_rate()
        # calculate_ivafe expects EUR per 1 USD (Banca d'Italia convention);
        # the live rate is USD per 1 EUR, so it must be inverted.
        rate_end = Decimal("1") / live_rate if live_rate else None
    else:
        price_end = _aapl_price(datetime.date(year, 12, 24), datetime.date(year, 12, 31), -1)
        rate_end = get_bdi_eur_usd_rate(datetime.date(year, 12, 31))

    data_available = all([price_start, price_end, rate_start, rate_end])

    sales = list(
        Sale.objects.filter(sale_date__year=year, deleted_at__isnull=True).order_by("sale_date")
    )
    if sales:
        net_gain_eur = sum(s.net_gain_eur for s in sales)
        sales_totals = {
            "qty": sum(s.total_qty for s in sales),
            "gross_proceeds_eur": sum(s.gross_proceeds_eur for s in sales),
            "cost_basis_eur": sum(s.cost_basis_eur for s in sales),
            "net_gain_eur": net_gain_eur,
            # Quadro RT (RT73) taxes the YEAR'S aggregate net gain (RT72), not the
            # sum of each sale's own gain-only tax — a loss on one sale must offset
            # a gain on another within the same year, per the non-qualified
            # substitute-tax rules.
            "tax_eur": max(Decimal("0"), net_gain_eur) * TAX_RATE,
        }
    else:
        sales_totals = None

    sold_lots = list(
        SaleLot.objects.filter(
            sale__sale_date__year=year, sale__deleted_at__isnull=True
        ).select_related("sale")
    )

    ctx = {
        "year": year,
        "available_years": available_years,
        "has_lots": bool(lots) or bool(sold_lots),
        "data_available": data_available,
        "is_in_progress_year": is_in_progress_year,
        "sales": sales,
        "sales_totals": sales_totals,
        "unmatched_count": unmatched_count,
    }
    if data_available and (lots or sold_lots):
        ivafe_data = calculate_ivafe(
            lots, price_start, price_end, rate_start, rate_end, year, sold_lots=sold_lots
        )
        rows = ivafe_data["rows"]
        year_start = datetime.date(year, 1, 1)
        year_length = 366 if calendar.isleap(year) else 365
        full_rows = [r for r in rows if r["days_held"] == year_length]
        partial_rows = [r for r in rows if r["days_held"] != year_length]
        for r in partial_rows:
            if r["value_start_eur"] is None:
                rate_acq = get_bdi_eur_usd_rate(r["lot"].date_acquired)
                r["value_start_eur"] = (
                    r["lot"].cost_basis * r["qty"] * rate_acq if rate_acq else None
                )

        # Lots acquired before the year and sold during it all share the same
        # days-held (Jan 1 -> sale date) regardless of their original acquisition
        # date or ESPP/RSU type, so group them by sale date for the Quadro RW
        # example — mirrors how full-year holdings are grouped into rw_full_year.
        groupable = [r for r in partial_rows if r["sold"] and r["lot"].date_acquired < year_start]
        rw_partial_rows = [
            r for r in partial_rows if not (r["sold"] and r["lot"].date_acquired < year_start)
        ]
        grouped_by_sale_date: dict[datetime.date, dict] = {}
        for r in groupable:
            group = grouped_by_sale_date.setdefault(
                r["lot"].sale.sale_date,
                {
                    "qty": Decimal("0"),
                    "value_start_eur": Decimal("0"),
                    "value_end_eur": Decimal("0"),
                    "days_held": r["days_held"],
                    "ivafe_eur": Decimal("0"),
                },
            )
            group["qty"] += r["qty"]
            group["value_start_eur"] += r["value_start_eur"]
            group["value_end_eur"] += r["value_end_eur"]
            group["ivafe_eur"] += r["ivafe_eur"]
        rw_partial_rows += list(grouped_by_sale_date.values())
        rw_partial_rows.sort(key=lambda r: r["days_held"], reverse=True)

        rw_full_year = (
            {
                "total_qty": sum(r["qty"] for r in full_rows),
                "value_start_eur": sum(r["value_start_eur"] for r in full_rows),
                "value_end_eur": sum(r["value_end_eur"] for r in full_rows),
                "days_held": year_length,
                "ivafe_eur": sum(r["ivafe_eur"] for r in full_rows),
            }
            if full_rows
            else None
        )

        # The per-lot IVAFE detail table reuses the same grouping as the Quadro RW
        # example above: Acquisto only has a single value on rows that still tie
        # back to one lot — grouped rows show "n/d" instead. Sorted by days held.
        detail_rows = []
        if rw_full_year:
            detail_rows.append(
                {
                    "qty": rw_full_year["total_qty"],
                    "value_start_eur": rw_full_year["value_start_eur"],
                    "value_end_eur": rw_full_year["value_end_eur"],
                    "days_held": rw_full_year["days_held"],
                    "ivafe_eur": rw_full_year["ivafe_eur"],
                    "date_acquired": None,
                }
            )
        for r in rw_partial_rows:
            if "lot" in r:
                detail_rows.append({**r, "date_acquired": r["lot"].date_acquired})
            else:
                detail_rows.append({**r, "date_acquired": None})
        detail_rows.sort(key=lambda r: r["days_held"], reverse=True)

        ctx.update(
            {
                "price_start": price_start,
                "price_end": price_end,
                "rate_start": rate_start,
                "rate_end": rate_end,
                "rw_full_year": rw_full_year,
                "rw_partial_rows": rw_partial_rows,
                "detail_rows": detail_rows,
                **ivafe_data,
            }
        )
    return render(request, "tasse.html", ctx)


@app.route("/novita/")
def releases_view(request):
    from django.shortcuts import render

    from releases import RELEASES

    return render(request, "releases.html", {"releases": RELEASES})


@app.route("/update/check/")
def update_check_view(request):
    from django.http import JsonResponse
    from django.views.decorators.http import require_POST

    import updater

    @require_POST
    def _handle(req):
        info = updater.check_for_update(force=True)
        if info is None:
            return JsonResponse(
                {"ok": False, "error": "Impossibile verificare gli aggiornamenti."}, status=503
            )
        return JsonResponse(
            {
                "ok": True,
                "update_available": info.update_available,
                "latest_version": info.latest_version,
                "release_url": info.release_url,
            }
        )

    return _handle(request)


@app.route("/update/apply/")
def update_apply_view(request):
    from django.http import JsonResponse
    from django.views.decorators.http import require_POST

    import updater

    @require_POST
    def _handle(req):
        bundle_path = updater.get_app_bundle_path()
        if bundle_path is None:
            return JsonResponse(
                {
                    "ok": False,
                    "error": "L'aggiornamento automatico è disponibile solo in Etrade Portfolio.app.",
                },
                status=400,
            )

        info = updater.check_for_update(force=True)
        if info is None or not info.update_available or not info.download_url:
            return JsonResponse(
                {"ok": False, "error": "Nessun aggiornamento disponibile per macOS."},
                status=400,
            )

        try:
            staged_app = updater.download_and_stage_update(info.download_url)
            updater.apply_staged_update_and_restart(staged_app, bundle_path)
        except updater.UpdateError as exc:
            return JsonResponse({"ok": False, "error": str(exc)}, status=502)

        return JsonResponse({"ok": True, "restarting": True})

    return _handle(request)


@app.route("/update/whats-new/dismiss/")
def whats_new_dismiss_view(request):
    from django.http import JsonResponse
    from django.views.decorators.http import require_POST

    import updater

    @require_POST
    def _handle(req):
        updater.dismiss_whats_new()
        return JsonResponse({"ok": True})

    return _handle(request)


@app.route("/simulate/lots/")
def simulate_lots(request):
    from django.shortcuts import render

    from prices import get_stock_price_usd

    lots = list(Lot.objects.all())
    plan_groups = [
        ("ESPP", [lot for lot in lots if lot.plan_type == Lot.ESPP], "espp"),
        ("RSU", [lot for lot in lots if lot.plan_type == Lot.RSU], "rsu"),
    ]
    price_usd = get_stock_price_usd()
    return render(
        request, "partials/lot_tables.html", {"plan_groups": plan_groups, "price_usd": price_usd}
    )


if __name__ == "__main__":  # pragma: no cover
    import sys

    if len(sys.argv) > 1 and sys.argv[1] != "run":
        app.manage(sys.argv[1:])
    else:
        app.run()
