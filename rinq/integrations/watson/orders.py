"""Watson order lookup: a caller's orders from Jed (Buz) and Sid (SBOS).

Both answer "this caller's open orders and recent quotes" by phone and/or
email, from a local copy (Jed) or a read-only SBOS query (Sid), fast enough to
ask while the phone rings. Stuart (Rosie) uses the same pair. This replaced
Otto (2026-12-02): Tina used to download every open order in the company on
each call and match the caller's Clara card by exact email or name, and never
saw SBOS.
"""

import logging
import os
import time

try:
    from shared.http_client import BotHttpClient
except ImportError:
    from rinq.vendor.http_client import BotHttpClient

from rinq.integrations.base import OrderLookup

logger = logging.getLogger(__name__)

TIMEOUT = 3          # seconds; this runs while the phone rings
STORES_TTL = 600     # re-ask Sid which stores are on SBOS every 10 min

# Sid's stage -> the status words staff already know from Buz
SBOS_STATUS = {
    'quote': 'Quote',
    'in_progress': 'Work in Progress',
    'complete': 'Invoiced (Complete)',
    'cancelled': 'Cancelled',
}


def _url(bot: str) -> str:
    return (os.environ.get(f'WATSON_{bot.upper()}_URL')
            or f'https://{bot}.watsonblinds.com.au').rstrip('/')


class WatsonOrderLookup(OrderLookup):
    """Caller orders from Jed + Sid."""

    def __init__(self):
        self._jed = None
        self._sid = None
        self._sbos_stores = None
        self._stores_at = 0.0

    @property
    def jed(self) -> BotHttpClient:
        if self._jed is None:
            self._jed = BotHttpClient(_url('jed'), timeout=TIMEOUT)
        return self._jed

    @property
    def sid(self) -> BotHttpClient:
        if self._sid is None:
            self._sid = BotHttpClient(_url('sid'), timeout=TIMEOUT)
        return self._sid

    def _stores_on_sbos(self) -> list:
        if self._sbos_stores is not None and time.time() - self._stores_at < STORES_TTL:
            return self._sbos_stores
        try:
            resp = self.sid.get('/api/stores')
            if resp.status_code == 200:
                self._sbos_stores = [s['key'] for s in resp.json().get('stores', [])
                                     if s.get('system') == 'sbos']
                self._stores_at = time.time()
                return self._sbos_stores
            logger.warning(f"Sid stores failed: HTTP {resp.status_code}")
        except Exception as e:
            logger.warning(f"Sid stores failed: {e}")
        return self._sbos_stores or []

    def get_caller_orders(self, phone: str = None, email: str = None) -> list[dict]:
        if not phone and not email:
            return []
        params = {}
        if phone:
            params['phone'] = phone
        if email:
            params['email'] = email

        buz = []
        try:
            resp = self.jed.get('/api/orders/by-contact', params=params)
            if resp.status_code == 200:
                buz = [{
                    'order_no': o.get('order_no'),
                    'store': o.get('org_key'),
                    'system': 'buz',
                    'status': o.get('status'),
                    'customer': o.get('customer'),
                    'reference': o.get('reference'),
                    'date': o.get('date'),
                    'dispatch_date': o.get('dispatch_date'),
                    'dispatch_status': o.get('dispatch_status'),
                } for o in resp.json().get('orders', [])]
            else:
                logger.warning(f"Jed caller orders failed: HTTP {resp.status_code}")
        except Exception as e:
            logger.warning(f"Jed caller orders failed: {e}")

        sbos = []
        for store in self._stores_on_sbos():
            try:
                resp = self.sid.get('/api/orders/by-contact', params={**params, 'store': store})
                if resp.status_code != 200:
                    logger.warning(f"Sid caller orders failed for {store}: HTTP {resp.status_code}")
                    continue
                for o in resp.json().get('orders', []):
                    status = SBOS_STATUS.get(o.get('stage'), 'Work in Progress')
                    if status == 'Cancelled':
                        continue
                    sbos.append({
                        'order_no': o.get('number'),
                        'store': o.get('store') or store,
                        'system': 'sbos',
                        'status': status,
                        'customer': o.get('customer'),
                        'reference': o.get('reference'),
                        'date': o.get('date'),
                        'dispatch_date': None,
                        'buz_ref': o.get('buz_ref'),
                    })
            except Exception as e:
                logger.warning(f"Sid caller orders failed for {store}: {e}")

        # An SBOS order made from a Buz quote is the same job: show it once, as SBOS
        moved = {str(o['buz_ref']).upper() for o in sbos if o.get('buz_ref')}
        buz = [o for o in buz if str(o.get('order_no') or '').upper() not in moved]
        return sorted(buz + sbos, key=lambda o: o.get('date') or '', reverse=True)
