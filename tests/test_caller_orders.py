"""A caller's orders on Tina's phone screen come from Jed (Buz) + Sid (SBOS),
looked up by the number calling (2026-12-02; replaced Otto)."""
from datetime import date
from types import SimpleNamespace

from rinq.integrations.watson.orders import WatsonOrderLookup
from rinq.services.caller_enrichment import summarise_orders


class Resp:
    def __init__(self, body, status=200):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


class FakeClient:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def get(self, path, params=None):
        self.calls.append((path, dict(params or {})))
        a = self.answers.get(path)
        if isinstance(a, Exception):
            raise a
        return a if a is not None else Resp({}, 404)


def lookup(jed, sid):
    lk = WatsonOrderLookup()
    lk._jed, lk._sid = FakeClient(jed), FakeClient(sid)
    return lk


STORES = Resp({'stores': [{'key': 'bay', 'system': 'sbos'}, {'key': 'canberra', 'system': 'buz'}]})


def test_buz_and_sbos_orders_merged_by_phone_and_moved_quote_shown_once():
    lk = lookup(
        {'/api/orders/by-contact': Resp({'orders': [
            {'order_no': '8029.B', 'org_key': 'bay', 'status': 'Quote', 'date': '2026-11-01'},
            {'order_no': '6529.A', 'org_key': 'canberra', 'status': 'Work in Progress',
             'date': '2026-10-01', 'dispatch_date': '2026-12-04', 'customer': 'Sally Smith'}]})},
        {'/api/stores': STORES, '/api/orders/by-contact': Resp({'orders': [
            {'number': 'SBB1012', 'store': 'bay', 'stage': 'in_progress', 'date': '2026-11-25',
             'buz_ref': '8029.B'},
            {'number': 'QBB0099', 'store': 'bay', 'stage': 'cancelled', 'date': '2026-11-26'}]})})
    got = lk.get_caller_orders(phone='0412345678')
    assert [o['order_no'] for o in got] == ['SBB1012', '6529.A']
    assert lk._jed.calls[0] == ('/api/orders/by-contact', {'phone': '0412345678'})
    assert lk._sid.calls[1] == ('/api/orders/by-contact', {'phone': '0412345678', 'store': 'bay'})


def test_one_source_down_still_shows_the_other():
    lk = lookup({'/api/orders/by-contact': RuntimeError('timeout')},
                {'/api/stores': STORES, '/api/orders/by-contact': Resp({'orders': [
                    {'number': 'SBB1012', 'store': 'bay', 'stage': 'in_progress'}]})})
    assert [o['order_no'] for o in lk.get_caller_orders(phone='0412345678')] == ['SBB1012']


def test_summary_priority_and_what_is_listed():
    orders = [
        {'order_no': 'A', 'status': 'Work in Progress', 'store': 'bay', 'dispatch_date': '2026-12-03'},
        {'order_no': 'B', 'status': 'Quote', 'store': 'bay'},
        {'order_no': 'C', 'status': 'Invoiced (Complete)', 'store': 'bay'},
    ]
    s = summarise_orders(orders, today=date(2026, 12, 2))
    assert (s['active_orders'], s['quotes'], s['priority']) == (1, 1, 'high')
    assert [o['order_no'] for o in s['orders']] == ['A', 'B']
    assert summarise_orders([orders[1]], today=date(2026, 12, 2))['priority'] == 'normal'
    assert summarise_orders([orders[2]]) is None


def test_caller_with_no_clara_card_is_named_from_their_order(monkeypatch):
    from rinq.services import caller_enrichment as ce
    import rinq.integrations as integ
    svc = ce.CallerEnrichmentService()
    monkeypatch.setattr(svc, '_lookup_call_history', lambda n: {'total_calls': 0})
    monkeypatch.setattr(svc, '_lookup_customer_by_phone', lambda n: None)
    monkeypatch.setattr(svc, '_lookup_address_book', lambda n: None)
    monkeypatch.setattr(integ, 'get_order_lookup', lambda: SimpleNamespace(
        get_caller_orders=lambda phone, email: [
            {'order_no': 'SBB1012', 'status': 'Work in Progress', 'customer': 'Sally Smith'}]))
    r = svc.enrich_caller('+61412345678')
    assert r['customer_name'] == 'Sally Smith' and r['priority'] == 'medium'
