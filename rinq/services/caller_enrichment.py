"""
Caller enrichment service for Rinq.

Looks up caller information from customer and order integrations
to provide context about who is calling.

TODO: consolidate the multiple `enrich_caller()` calls fired per inbound call
(queue entry in api/routes.py:1759 and 3200, AI receptionist redirect at 118,
customer-panel lookup at 217). Each one independently queries Clara, and Clara
merge artifacts can return different customers across queries — visible to the
agent as the customer panel naming a different person than the in-call card.
The right shape is a single per-call enrichment stamped once and read by all
consumers. `enrich_from_active_call()` is a tactical fix for the panel only.
"""

import json
import logging
from typing import Optional

from rinq.database.db import get_db

logger = logging.getLogger(__name__)


class CallerEnrichmentService:
    """Service to enrich caller data from customer and order integrations."""

    def enrich_caller(self, phone_number: str) -> dict:
        """
        Look up caller information by phone number.

        Returns:
            Dict with:
                customer_id: Clara customer ID (if found)
                customer_name: Customer name (if found)
                customer_email: Customer email (if found)
                order_data: JSON string with order info (if found)
                priority: 'high', 'medium', 'normal', or 'unknown'
                priority_reason: Why this priority was assigned
                call_history: Dict with total_calls, recent_calls, last_call_date
        """
        result = {
            'customer_id': None,
            'customer_name': None,
            'customer_email': None,
            'order_data': None,
            'priority': 'unknown',
            'priority_reason': 'No customer record found',
        }

        # Guard: withheld caller ID ('anonymous') and malformed/short numbers
        # can't identify anyone. Looking them up against fuzzy substring search
        # returns false matches (see is_lookupable_number), so bail early and
        # treat the caller as anonymous instead of stamping a wrong customer.
        from rinq.services.phone import is_lookupable_number
        if not is_lookupable_number(phone_number):
            result['call_history'] = {'total_calls': 0, 'recent_calls': [], 'last_call_date': None}
            result['priority_reason'] = 'Anonymous / withheld caller'
            return result

        # Step 1: Look up call history from local database (always do this)
        # Even for unknown callers, we may have talked to them before
        call_history = self._lookup_call_history(phone_number)
        result['call_history'] = call_history

        # Step 2: Look up customer in Clara by phone
        customer = self._lookup_customer_by_phone(phone_number)
        if customer:
            result['customer_id'] = customer.get('id')
            result['customer_name'] = customer.get('name')
            result['customer_email'] = customer.get('primary_email') or customer.get('email')
            result['priority'] = 'normal'
            result['priority_reason'] = 'Known customer'

        # Step 3: their orders (Jed + Sid), by the number calling - and the
        # card's email, which finds orders saved under another number
        order_info = self._lookup_orders(phone_number, result['customer_email'])
        if order_info:
            result['order_data'] = json.dumps(order_info)
            result['priority'] = order_info['priority']
            result['priority_reason'] = order_info['priority_reason']
            if not result['customer_name'] and order_info.get('customer'):
                # No Clara card, but an order has this number on it
                result['customer_name'] = order_info['customer']

        if not result['customer_name']:
            # No CRM record — check address book for a name match by mobile
            ab_match = self._lookup_address_book(phone_number)
            if ab_match:
                result['customer_name'] = ab_match['name']
                result['priority'] = 'normal'
                result['priority_reason'] = 'Known contact (address book)'

        return result

    def enrich_from_active_call(self, phone_number: str) -> Optional[dict]:
        """Reuse enrichment from the most recent queued_calls entry for this number.

        Returns the same shape as `enrich_caller()` but without querying Clara
        or the order look-up — the queue path has already done that. Returns None if no
        recent queue entry exists (caller bypassed the queue, outbound call,
        old number).
        """
        try:
            from rinq.services.phone import to_e164, is_lookupable_number
            if not is_lookupable_number(phone_number):
                return None
            normalized = to_e164(phone_number)
            db = get_db()
            cached = db.get_active_queue_enrichment(normalized)
            if cached is None:
                return None

            result = {
                'customer_id': cached.get('customer_id'),
                'customer_name': cached.get('customer_name'),
                'customer_email': cached.get('customer_email'),
                'order_data': cached.get('order_data'),
                'priority': cached.get('priority') or 'unknown',
                'priority_reason': cached.get('priority_reason') or 'No customer record found',
                'call_history': self._lookup_call_history(phone_number),
            }

            # Mirror the live path's address-book fallback for unknown callers
            if not result['customer_name']:
                ab_match = self._lookup_address_book(phone_number)
                if ab_match:
                    result['customer_name'] = ab_match['name']
                    result['priority'] = 'normal'
                    result['priority_reason'] = 'Known contact (address book)'

            return result
        except Exception as e:
            logger.warning(f"Active-call enrichment reuse failed for {phone_number}: {e}")
            return None

    def _lookup_customer_by_phone(self, phone_number: str) -> Optional[dict]:
        """Search for a customer by phone number via customer lookup integration."""
        from rinq.integrations import get_customer_lookup
        lookup = get_customer_lookup()
        if not lookup:
            return None
        return lookup.find_by_phone(phone_number)

    MAX_ORDERS_SHOWN = 5

    def _lookup_orders(self, phone_number: str, customer_email: str = None) -> Optional[dict]:
        """The caller's orders, summarised for the phone screen. None if none."""
        from rinq.integrations import get_order_lookup
        order_lookup = get_order_lookup()
        if not order_lookup:
            return None
        try:
            orders = order_lookup.get_caller_orders(phone=phone_number, email=customer_email)
        except Exception as e:
            logger.error(f"Error looking up orders: {e}")
            return None
        return summarise_orders(orders, self.MAX_ORDERS_SHOWN)

    def _lookup_address_book(self, phone_number: str) -> dict | None:
        """Check the tenant address book for this number."""
        try:
            from rinq.services.address_book_sync import _normalise_mobile
            e164 = _normalise_mobile(phone_number)
            if not e164:
                return None
            db = get_db()
            return db.get_address_book_by_mobile(e164)
        except Exception as e:
            logger.warning(f"Address book lookup failed for {phone_number}: {e}")
            return None

    def _lookup_call_history(self, phone_number: str) -> dict:
        """Look up call history from local call_log database.

        Args:
            phone_number: Phone number to search for

        Returns:
            dict with:
                - total_calls: Total call count
                - recent_calls: List of recent calls
                - last_call_date: Date of most recent call
        """
        try:
            db = get_db()
            history = db.get_call_history_by_phone(phone_number, limit=10)
            return {
                'total_calls': history.get('total_calls', 0),
                'recent_calls': history.get('calls', []),
                'last_call_date': history.get('last_call_date'),
            }
        except Exception as e:
            logger.error(f"Error looking up call history: {e}")
            return {'total_calls': 0, 'recent_calls': [], 'last_call_date': None}


# Singleton
_enrichment_service = None


def get_enrichment_service() -> CallerEnrichmentService:
    """Get caller enrichment service singleton."""
    global _enrichment_service
    if _enrichment_service is None:
        _enrichment_service = CallerEnrichmentService()
    return _enrichment_service


# Buz install statuses that mean the date is agreed with the customer - the
# SAME list Stuart uses (bot-team rosie/services/conversation_service.py
# CONFIRMED_STATUSES; change both together). Pre-Book is agreed: production
# has committed and the customer has OK'd the visit. Re-Booked is a visit
# moved to a new agreed date. Held is only pencilled in, and Unconfirmed is a
# date Buz puts on every job by itself - neither is shown.
CONFIRMED_STATUSES = ('confirmed', 're-booked', 'confirmed cbf',
                      'pre-book', 'pre-booked', 'prebook')


def install_confirmed(order: dict) -> bool:
    """Is the order's dispatch date agreed with the customer? Anything not in
    CONFIRMED_STATUSES - or no status - hides the date rather than shows a
    wrong one."""
    return str(order.get('dispatch_status') or '').strip().lower() in CONFIRMED_STATUSES


def summarise_orders(orders: list, max_shown: int = 5, today=None) -> Optional[dict]:
    """Jed/Sid orders -> what the phone screen shows. Completed and cancelled
    are left out; quotes are listed but not counted as active orders.

    Only an agreed install date (CONFIRMED_STATUSES, as Stuart) is shown or
    counts towards "due within 48 hours" - Buz's own Unconfirmed placeholder
    read as a firm "Due" date (Derek 2026-12-02)."""
    from datetime import date, datetime, timedelta
    from zoneinfo import ZoneInfo
    today = today or datetime.now(ZoneInfo('Australia/Sydney')).date()

    shown = [o for o in orders or []
             if o.get('status') and not o['status'].startswith(('Invoiced', 'Cancelled'))]
    if not shown:
        return None
    active = [o for o in shown if o['status'] != 'Quote']

    soon = None
    for o in active:
        if not install_confirmed(o):
            continue
        try:
            d = date.fromisoformat(str(o.get('dispatch_date') or '')[:10])
        except ValueError:
            continue
        if today <= d and (soon is None or d < soon):
            soon = d

    if soon and soon <= today + timedelta(days=2):
        priority, reason = 'high', 'Order due within 48 hours'
    elif active:
        priority, reason = 'medium', 'Has active orders'
    else:
        priority, reason = 'normal', 'Recent quote'

    return {
        'active_orders': len(active),
        'quotes': len(shown) - len(active),
        'next_installation': soon.isoformat() if soon else None,
        'order_summary': f"{len(active)} active order(s)",
        'orders': [{**{k: o.get(k) for k in ('order_no', 'store', 'system', 'status', 'reference')},
                    'dispatch_date': o.get('dispatch_date') if install_confirmed(o) else None}
                   for o in shown[:max_shown]],
        'customer': shown[0].get('customer'),
        'priority': priority,
        'priority_reason': reason,
    }
