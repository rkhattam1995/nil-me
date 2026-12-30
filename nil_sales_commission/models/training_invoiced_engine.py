"""Pure calculation helpers for the invoiced-training preview.

No employee-specific rates or policy values are stored in source control.
Amounts are supplied in USD; margin values are percentage points.
"""
import re
from math import isfinite


def is_completed_stage(name):
    """Stage names may carry icons or spaces, e.g. "Completed \u2705"."""
    return re.sub(r'\W', '', name or '').lower() == 'completed'


def commission_rate(margin, lower_margin, upper_margin, lower_rate, middle_rate, upper_rate):
    if margin is None or not isfinite(margin):
        return None
    margin = round(margin, 8)
    if margin >= upper_margin:
        return upper_rate
    if margin >= lower_margin:
        return middle_rate
    return lower_rate


def explicit_rate_card(computed_total, rate_per_seat, seats):
    """Read the actual LCP card, including explicitly entered Cash cards.

    Never substitute sales price, invoice net revenue or profit for a card.
    """
    if computed_total and computed_total > 0:
        return computed_total
    return max(rate_per_seat or 0.0, 0.0) * max(seats or 0, 0)


def allocate_rate_card(invoiced_usd, contract_usd, rate_card_usd, already_allocated_usd, *, full_quantity=False, refund_factor=1.0):
    """Allocate only the newly billed portion, never more than the card."""
    if contract_usd <= 0 or rate_card_usd <= 0:
        return None
    fraction = (max(min(refund_factor, 1.0), 0.0) if full_quantity
                else max(invoiced_usd, 0.0) / contract_usd)
    remaining = max(rate_card_usd - max(already_allocated_usd, 0.0), 0.0)
    return min(rate_card_usd * fraction, remaining)


def net_refund_factor(invoice_amount, refund_amount):
    if invoice_amount <= 0:
        return 0.0
    return max(1.0 - max(refund_amount, 0.0) / invoice_amount, 0.0)


def late_factor(months, monthly_pct):
    """Share of the commission left after a deduction per month of delay."""
    return max(1.0 - max(months, 0) * max(monthly_pct, 0.0) / 100.0, 0.0)


def threshold_eligible(cumulative, period_total, threshold, retroactive=False):
    return (period_total if retroactive else cumulative) + 1e-8 >= threshold


def invoiced_estimate(basis, potential, needs_review=False):
    """Return margin-based estimate independently of settlement thresholds."""
    if needs_review or basis <= 0:
        return 0.0, 0.0
    return potential / basis * 100.0, potential
