"""
What the storefront is told about delivery.

These models used to live inside `api/v1/delivery.py`, which was fine while one
router served them. `POST /orders/preview` now answers the same question as part
of a larger one — it prices the whole order off a single call to
`delivery_service.price`, so the checkout gets the fee, the free-delivery
countdown and the arrival estimate from the same pricing it gets the total from,
rather than asking the courier twice. Two routers serving one shape means the
shape belongs in `schemas`.
"""

from __future__ import annotations

from pydantic import BaseModel


class DeliveryEstimateResponse(BaseModel):
    #: ISO 8601, on the shop's clock.
    at: str
    precision: str


class DeliveryBandResponse(BaseModel):
    """One emirate at one speed: what delivery costs there, as a range."""

    #: The emirate, never the operational zone — `public_zone_name`'s rule.
    emirate: str
    #: `express` is the same day, `next_day` is not. As `DeliveryAreaResponse`.
    speed: str
    #: The cheapest and dearest zone in the band. Null when any of it is priced
    #: from a live courier quote, where no figure can be published.
    fee_min: float | None = None
    fee_max: float | None = None
    #: The basket that earns free delivery, over the zones that charge at all.
    #: Null when some zone in the band never waives its fee. Both zero when the
    #: whole band is free at any basket.
    free_from_min: float | None = None
    free_from_max: float | None = None


class DeliveryQuoteResponse(BaseModel):
    #: Null until there is something to price — no pin yet, or a pin nothing can
    #: be delivered to. `serviceable` is what tells the two apart.
    delivery_fee: float | None = None
    base_fee: float | None = None
    free_delivery_applied: bool
    #: Whether free delivery reaches this pin at all. False in the areas priced
    #: from a live courier quote — there is no fee of ours to waive there, only
    #: a bill that arrives whatever the basket is worth.
    free_delivery_available: bool = True
    #: The basket that earns free delivery *at this pin*. Thresholds vary by
    #: zone, so this is the zone's own number wherever one has resolved.
    #:
    #: **Null before a pin exists.** Thresholds stopped being national when the
    #: outer zones went fixed-fee — every zone answers for itself now, so with no
    #: pin there is genuinely no figure to name. This field was left as a
    #: required `float` when `price()` changed, and since FastAPI validates the
    #: response, a quote with no pin raised `ResponseValidationError` and the
    #: checkout got a 500 on its very first call. The storefront had already
    #: been written for `number | null`; only this line disagreed.
    free_threshold: float | None = None
    #: True when there is no resolved zone behind the threshold above — i.e. no
    #: pin has been dropped, and `free_threshold` is therefore null. Copy driven
    #: by it must stay hedged until it turns false. Defaulted so an older client
    #: that does not read it behaves exactly as before.
    free_threshold_provisional: bool = False
    remaining_for_free: float
    zone_name: str | None = None
    in_known_zone: bool
    #: When the order should arrive, and how precisely. `precision` is "time"
    #: where the schedule is ours to read and "day" where it is not. Null until
    #: there is a pin to read it from.
    delivery_estimate: DeliveryEstimateResponse | None = None
    #: False when we cannot deliver to this pin at all. The checkout says so and
    #: refuses to submit; the API refuses the order too, so the two agree.
    serviceable: bool = True
