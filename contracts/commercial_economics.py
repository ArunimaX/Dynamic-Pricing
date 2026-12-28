"""Typed immutable contracts for Phase 2A-BV commercial economics analysis.

Analysis-only contracts using exact `Decimal` monetary values. Never enable autonomous
price changes or stock transfers.
"""
from decimal import Decimal
from enum import StrEnum

from pydantic import Field, field_validator

from contracts.models import _Strict

COMMERCIAL_ECONOMICS_SCHEMA_VERSION = "1.0.0"


class BreakEvenClassification(StrEnum):
    PROFITABLE_WITHOUT_HALO = "PROFITABLE_WITHOUT_HALO"
    HALO_DEPENDENT = "HALO_DEPENDENT"
    NO_FINITE_BREAK_EVEN = "NO_FINITE_BREAK_EVEN"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
    COMMERCIALLY_INFEASIBLE = "COMMERCIALLY_INFEASIBLE"


class TransferEconomicsClassification(StrEnum):
    STOCK_FEASIBLE = "STOCK_FEASIBLE"
    FINANCIALLY_PROFITABLE = "FINANCIALLY_PROFITABLE"
    INSUFFICIENT_FINANCIAL_EVIDENCE = "INSUFFICIENT_FINANCIAL_EVIDENCE"
    OPERATIONALLY_INFEASIBLE = "OPERATIONALLY_INFEASIBLE"


class EstimateKind(StrEnum):
    POINT_ESTIMATE = "POINT_ESTIMATE"
    SCENARIO_DISTRIBUTION = "SCENARIO_DISTRIBUTION"
    DETERMINISTIC_BOUND = "DETERMINISTIC_BOUND"
    OPERATIONAL_THRESHOLD = "OPERATIONAL_THRESHOLD"


class OptionEconomicsResult(_Strict):
    sku: str = Field(min_length=1)
    option_name: str = Field(min_length=1)
    currency: str = Field(default="GBP", pattern=r"^[A-Z]{3}$")
    horizon_days: int = Field(gt=0)
    feasible: bool
    current_price: Decimal
    proposed_price: Decimal
    unit_cost: Decimal | None
    hold_expected_units: Decimal
    proposed_expected_units: Decimal
    incremental_units: Decimal
    hold_sku_gm: Decimal | None
    proposed_sku_gm: Decimal | None
    delta_sku_gm: Decimal | None
    assumed_halo_per_extra_unit: Decimal
    delta_halo_contribution: Decimal | None
    additional_incremental_costs: Decimal
    delta_total_contribution: Decimal | None
    break_even_halo_per_unit: Decimal | None
    classification: BreakEvenClassification
    estimate_kind: EstimateKind = EstimateKind.POINT_ESTIMATE
    note: str = ""

    @field_validator(
        "current_price", "proposed_price", "hold_expected_units",
        "proposed_expected_units", "incremental_units",
        "assumed_halo_per_extra_unit", "additional_incremental_costs",
    )
    @classmethod
    def _finite_required(cls, v: Decimal) -> Decimal:
        if not v.is_finite():
            raise ValueError("monetary/quantity value must be finite")
        return v


class TransferEconomicsResult(_Strict):
    sku: str = Field(min_length=1)
    currency: str = Field(default="GBP", pattern=r"^[A-Z]{3}$")
    recipient_shortage: int = Field(ge=0)
    case_pack_units: int = Field(gt=0)
    minimum_case_pack_transfer: int = Field(ge=0)
    donor_spare: int = Field(ge=0)
    lane_capacity_units: int | None = None
    arrives_within_window: bool
    stock_feasible: bool
    expected_recovered_units: int = Field(ge=0)
    excess_transferred_units: int = Field(ge=0)
    unit_sales_contribution: Decimal | None
    recovered_sales_contribution: Decimal | None
    transfer_cost_total: Decimal | None
    handling_cost_total: Decimal | None
    donor_opportunity_loss: Decimal | None
    incremental_holding_cost: Decimal | None
    net_incremental_contribution: Decimal | None
    transport_only_break_even_unit_contribution: Decimal | None
    transport_only_break_even_units: Decimal | None
    classification: TransferEconomicsClassification
    missing_cost_inputs: list[str] = Field(default_factory=list)
    note: str = ""
