"""Stuart puts a caller through to a named staff member.

The caller asks Stuart for someone; Rosie redirects the call to Tina, which
holds the caller, rings that person's devices, hands whoever answers to
Rosie for a briefing, then joins them to the caller (connect) or sends the
caller back to Stuart (decline / no answer)."""

from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

KEY = 'test-bot-key'
PROXIED = {'X-Forwarded-For': '1.2.3.4'}
PHIL = 'phil.smith@watsonblinds.com.au'
ANNA = 'anna@watsonblinds.com.au'
CUSTOMER = 'CAcust1'
CALLER = '+61400111222'


@pytest.fixture
def twilio(monkeypatch):
    """The put-through's own view of Twilio: calls placed, calls redirected,
    calls hung up, and whether the caller is still on the line."""
    import rinq.api.stuart_put_through_routes as stp
    import rinq.services.sip as sip
    import rinq.api.ai_test_routes as atr
    state = SimpleNamespace(created=[], updates=[], customer_on=True, rosie_up=True)
    monkeypatch.setattr(atr, 'rosie_is_up', lambda: state.rosie_up)

    def create(**kw):
        state.created.append(kw)
        return SimpleNamespace(sid=f"CAleg{len(state.created)}")

    def calls(sid):
        return SimpleNamespace(update=lambda **kw: state.updates.append((sid, kw)),
                               fetch=lambda: SimpleNamespace(status='in-progress'))
    calls.create = create
    fake = SimpleNamespace(client=SimpleNamespace(calls=calls), capture_for_thread=lambda: None)
    monkeypatch.setattr(stp, 'get_twilio_service', lambda: fake)
    monkeypatch.setattr(stp, 'start_twilio_thread', lambda fn, *a, **k: fn())
    monkeypatch.setattr(stp, 'customer_on_call', lambda sid, db=None: state.customer_on)
    monkeypatch.setattr(sip, 'get_sip_domain', lambda: None)
    return state


@pytest.fixture
def store(make_store):
    s = make_store(name='Shoalhaven').with_staff(PHIL, ANNA)
    for email in (PHIL, ANNA):
        s.db.create_staff_extension(email, 'test')
        s.db.set_staff_extension_active(email, True, 'test')
    s.db.upsert_user({'sid': 'USphil', 'username': 'phil', 'friendly_name': 'Phil Smith',
                      'staff_email': PHIL, 'is_active': 1, 'synced_at': '2026-12-01'})
    return s


def _redirect_target(body):
    start = body.index('<Redirect method="POST">') + len('<Redirect method="POST">')
    return body[start:body.index('</Redirect>')].replace('&amp;', '&')


def _start(client, store, email=PHIL, name='Phil Smith'):
    r = client.post('/api/voice/stuart-put-through',
                    query_string={'email': email, 'name': name, 'test': '1', 'assistant': 'stuart'},
                    data={'CallSid': CUSTOMER, 'From': CALLER, 'To': store.number,
                          'AccountSid': 'ACwatson'})
    assert r.status_code == 200, r.get_data(as_text=True)
    return r.get_data(as_text=True)


def _group(store):
    return store.db.get_latest_transfer_ring_group(CUSTOMER, 'stuart_pt:')


def _leg_post(client, path, group, leg, extra=None, data=None):
    return client.post(path, query_string={'customer': CUSTOMER, 'group': group['group_key'], **(extra or {})},
                       data={'CallSid': leg, 'AccountSid': 'ACwatson', **(data or {})})


# ---------------------------------------------------------------------------
# Who may be put through
# ---------------------------------------------------------------------------

def _ask(client, store_name, headers=None):
    return client.get('/api/stuart/put-through-staff',
                      query_string={'tenant': 'watson', 'store': store_name},
                      headers=headers if headers is not None else {**PROXIED, 'X-API-Key': KEY})


def test_staff_list_is_the_store_queue_with_names(client, store, monkeypatch):
    monkeypatch.setenv('BOT_API_KEY', KEY)
    manager = 'mgr@watsonblinds.com.au'
    store.db.add_queue_manager(store.queue_id, manager, 'test')
    store.db.create_staff_extension(manager, 'test')
    store.db.set_staff_extension_active(manager, True, 'test')
    r = _ask(client, 'shoalhaven')
    assert r.status_code == 200
    assert r.get_json() == {'staff': [
        {'email': ANNA, 'name': 'Anna'},           # email local part (queue order)
        {'email': PHIL, 'name': 'Phil Smith'},     # users.friendly_name
        {'email': manager, 'name': 'Mgr'},         # queue managers too
    ]}


def test_opted_out_and_inactive_staff_are_left_out(client, store, monkeypatch):
    monkeypatch.setenv('BOT_API_KEY', KEY)
    store.db.set_staff_put_through(ANNA, False, 'test')
    store.db.add_queue_member(store.queue_id, 'gone@watsonblinds.com.au', 9, 'test')  # no extension
    assert _ask(client, 'Shoalhaven').get_json() == {'staff': [{'email': PHIL, 'name': 'Phil Smith'}]}


def test_unknown_store_is_empty(client, store, monkeypatch):
    monkeypatch.setenv('BOT_API_KEY', KEY)
    assert _ask(client, 'Nowhere').get_json() == {'staff': []}


def test_staff_list_is_bot_only(client, store):
    with client.session_transaction() as s:
        s['user_id'] = 1
        s['user_email'] = 'someone@watsonblinds.com.au'
    assert _ask(client, 'Shoalhaven', headers=PROXIED).status_code == 403


def test_admin_can_untick_and_tick(client, store, monkeypatch):
    import rinq.web.routes as web
    monkeypatch.setattr(web, 'get_current_user', lambda: SimpleNamespace(email='admin@x'))
    view = web.update_staff_put_through.__wrapped__
    with client.application.test_request_context(method='POST', data={'stuart_put_through': '0'}):
        view(ANNA)
    assert store.db.get_staff_extension(ANNA)['stuart_put_through'] == 0
    with client.application.test_request_context(method='POST',
                                                 data={'stuart_put_through': ['0', '1']}):
        view(ANNA)
    assert store.db.get_staff_extension(ANNA)['stuart_put_through'] == 1


# ---------------------------------------------------------------------------
# Holding the caller and ringing
# ---------------------------------------------------------------------------

def test_caller_is_held_and_every_device_rings(client, store, twilio):
    store.db.update_staff_extension(PHIL, {'forward_to': '+61411222333'}, 'test')
    body = _start(client, store)

    join = _redirect_target(body)
    assert '/api/voice/conference/join' in join
    assert parse_qs(urlparse(join).query) == {'room': [f'stuart_pt_{CUSTOMER}'], 'role': ['caller']}

    browser, mobile = twilio.created
    assert browser['to'] == 'client:phil_smith_at_watsonblinds_com_au'
    assert browser['from_'] == CALLER and browser['timeout'] == 25
    assert '/api/voice/stuart-put-through/staff-answer?' in browser['url']
    assert '/api/voice/stuart-put-through/leg-status?' in browser['status_callback']
    assert browser['status_callback_event'] == ['answered', 'completed']
    # The mobile is screened, and shows a number we own
    assert mobile['to'] == '+61411222333'
    assert '/api/voice/mobile-screen?' in mobile['url'] and 'staff-answer' in mobile['url']
    assert mobile['from_'] == store.number
    group = _group(store)
    assert group['expected'] == 2
    assert group['context']['email'] == PHIL and group['context']['assistant'] == 'stuart'


def test_nothing_to_ring_goes_straight_back_to_stuart(client, store, twilio):
    store.db.set_dnd(PHIL, True, 'test')
    body = _start(client, store)
    url = _redirect_target(body)
    assert url.startswith('https://rosie.test/api/voice/answer?')
    assert parse_qs(urlparse(url).query) == {'call_sid': [CUSTOMER], 'test': ['1'],
                                             'assistant': ['stuart'], 'resume': ['no_answer']}
    assert twilio.created == []


def test_opted_out_person_is_not_rung(client, store, twilio):
    store.db.set_staff_put_through(PHIL, False, 'test')
    body = _start(client, store)
    assert 'resume=no_answer' in _redirect_target(body)
    assert twilio.created == []


# ---------------------------------------------------------------------------
# Answering
# ---------------------------------------------------------------------------

def _answer(client, group, leg):
    return _leg_post(client, '/api/voice/stuart-put-through/staff-answer', group, leg).get_data(as_text=True)


def test_first_to_answer_is_briefed_and_the_rest_stop_ringing(client, store, twilio):
    store.db.update_staff_extension(PHIL, {'forward_to': '+61411222333'}, 'test')
    _start(client, store)
    group = _group(store)

    url = _redirect_target(_answer(client, group, 'CAleg1'))
    assert url.startswith('https://rosie.test/api/voice/briefing?')
    assert parse_qs(urlparse(url).query) == {'customer': [CUSTOMER], 'email': [PHIL], 'name': ['Phil Smith'],
                                             'test': ['1'], 'assistant': ['stuart']}
    assert ('CAleg2', {'status': 'completed'}) in twilio.updates

    # The mobile pressing 1 a moment later is too late
    assert '<Hangup/>' in _answer(client, group, 'CAleg2')


def test_answer_after_the_caller_hung_up(client, store, twilio):
    _start(client, store)
    twilio.customer_on = False
    body = _answer(client, _group(store), 'CAleg1')
    assert 'the caller has hung up' in body and '<Hangup/>' in body


def test_answer_for_a_made_up_group_hangs_up(client, store, twilio):
    _start(client, store)
    body = _leg_post(client, '/api/voice/stuart-put-through/staff-answer',
                     {'group_key': 'xfer:nope'}, 'CAleg1').get_data(as_text=True)
    assert '<Hangup/>' in body and 'Redirect' not in body


# ---------------------------------------------------------------------------
# Nobody answers
# ---------------------------------------------------------------------------

def _status(client, group, leg, status):
    return _leg_post(client, '/api/voice/stuart-put-through/leg-status', group, leg,
                     data={'CallStatus': status})


def test_every_leg_dying_sends_the_caller_back_once(client, store, twilio):
    store.db.update_staff_extension(PHIL, {'forward_to': '+61411222333'}, 'test')
    _start(client, store)
    group = _group(store)

    _status(client, group, 'CAleg1', 'ringing')
    _status(client, group, 'CAleg1', 'no-answer')
    assert twilio.updates == []
    _status(client, group, 'CAleg2', 'completed')      # the mobile's voicemail, unscreened
    _status(client, group, 'CAleg2', 'completed')      # a repeat changes nothing

    back = [(sid, kw) for sid, kw in twilio.updates if sid == CUSTOMER]
    assert len(back) == 1
    assert 'resume=no_answer' in back[0][1]['url'] and back[0][1]['method'] == 'POST'


def test_winner_leg_ending_is_left_to_rosie(client, store, twilio):
    _start(client, store)
    group = _group(store)
    _answer(client, group, 'CAleg1')
    _status(client, group, 'CAleg1', 'completed')
    assert [u for u in twilio.updates if u[0] == CUSTOMER] == []


def test_caller_hanging_up_stops_the_ringing(client, store, twilio, outside):
    store.db.log_call({'call_sid': CUSTOMER, 'direction': 'inbound', 'from_number': CALLER,
                       'to_number': store.number, 'status': 'ai_answered'})
    _start(client, store)
    group = _group(store)
    cancelled = []
    import rinq.api.routes as routes
    routes.get_twilio_service().client.calls = lambda sid: SimpleNamespace(
        update=lambda **kw: cancelled.append((sid, kw)), fetch=lambda: None)

    r = client.post('/api/voice/call-status', data={'CallSid': CUSTOMER, 'CallStatus': 'completed',
                                                    'CallDuration': '40', 'To': store.number})
    assert r.status_code == 200
    assert ('CAleg1', {'status': 'completed'}) in cancelled
    # The dying leg then can't send a caller who's gone back to Stuart
    _status(client, group, 'CAleg1', 'canceled')
    assert [u for u in twilio.updates if u[0] == CUSTOMER] == []


# ---------------------------------------------------------------------------
# After the briefing
# ---------------------------------------------------------------------------

def _done(client, outcome, leg='CAleg1'):
    r = client.post('/api/voice/stuart-put-through/staff-done',
                    query_string={'outcome': outcome, 'customer': CUSTOMER, 'room': f'stuart_pt_{CUSTOMER}'},
                    data={'CallSid': leg, 'AccountSid': 'ACwatson'})
    assert r.status_code == 200
    return r.get_data(as_text=True)


def test_connect_joins_the_caller_and_credits_the_staff_member(client, store, twilio):
    store.db.log_call({'call_sid': CUSTOMER, 'direction': 'inbound', 'from_number': CALLER,
                       'to_number': store.number, 'status': 'ai_answered', 'call_type': 'ai_receptionist'})
    _start(client, store)
    _answer(client, _group(store), 'CAleg1')

    join = _redirect_target(_done(client, 'connect'))
    assert parse_qs(urlparse(join).query) == {'room': [f'stuart_pt_{CUSTOMER}'], 'role': ['agent']}
    with store.db._get_conn() as conn:
        row = conn.execute("SELECT agent_email, status, answered_at FROM call_log WHERE call_sid = ?",
                           (CUSTOMER,)).fetchone()
    assert row['agent_email'] == PHIL and row['status'] == 'answered' and row['answered_at']
    assert [u for u in twilio.updates if u[0] == CUSTOMER] == []


def test_connect_after_the_caller_left(client, store, twilio):
    _start(client, store)
    _answer(client, _group(store), 'CAleg1')
    twilio.customer_on = False
    body = _done(client, 'connect')
    assert 'the caller has hung up' in body and '<Hangup/>' in body


def test_decline_sends_the_caller_back_and_hangs_up_the_staff_leg(client, store, twilio):
    _start(client, store)
    _answer(client, _group(store), 'CAleg1')
    body = _done(client, 'decline')
    assert '<Hangup/>' in body
    _done(client, 'decline')   # Twilio retrying doesn't move the caller twice
    back = [kw for sid, kw in twilio.updates if sid == CUSTOMER]
    assert len(back) == 1 and 'resume=declined' in back[0]['url']


# ---------------------------------------------------------------------------
# Staff member hung up mid-briefing (Rosie asks for the caller back)
# ---------------------------------------------------------------------------

def _return(client, outcome='declined', headers=None):
    return client.post('/api/stuart/put-through/return',
                       query_string={'tenant': 'watson', 'customer': CUSTOMER, 'outcome': outcome,
                                     'test': '1', 'assistant': 'sophie'},
                       headers=headers if headers is not None else {**PROXIED, 'X-API-Key': KEY})


def test_return_sends_the_caller_back_once(client, store, twilio, monkeypatch):
    monkeypatch.setenv('BOT_API_KEY', KEY)
    _start(client, store)
    _answer(client, _group(store), 'CAleg1')

    r = _return(client, 'no_answer')
    assert r.status_code == 200 and r.get_json() == {'ok': True, 'reason': 'returned'}
    back = [kw for sid, kw in twilio.updates if sid == CUSTOMER]
    assert len(back) == 1
    assert parse_qs(urlparse(back[0]['url']).query)['assistant'] == ['sophie']
    assert 'resume=no_answer' in back[0]['url']

    assert _return(client).get_json() == {'ok': False, 'reason': 'already_resolved'}
    assert len([u for u in twilio.updates if u[0] == CUSTOMER]) == 1


def test_return_after_connect_does_nothing(client, store, twilio, monkeypatch):
    monkeypatch.setenv('BOT_API_KEY', KEY)
    _start(client, store)
    _answer(client, _group(store), 'CAleg1')
    _done(client, 'connect')
    assert _return(client).get_json()['ok'] is False
    assert [u for u in twilio.updates if u[0] == CUSTOMER] == []


def test_return_when_the_caller_is_gone(client, store, twilio, monkeypatch):
    monkeypatch.setenv('BOT_API_KEY', KEY)
    _start(client, store)
    twilio.customer_on = False
    assert _return(client).get_json() == {'ok': False, 'reason': 'caller_gone'}


def test_return_checks_its_input_and_is_bot_only(client, store, twilio, monkeypatch):
    monkeypatch.setenv('BOT_API_KEY', KEY)
    assert _return(client, outcome='connect').status_code == 400
    with client.session_transaction() as s:
        s['user_id'] = 1
        s['user_email'] = 'someone@watsonblinds.com.au'
    assert _return(client, headers=PROXIED).status_code == 403


# ---------------------------------------------------------------------------
# Rosie unreachable during the briefing
# ---------------------------------------------------------------------------

def test_briefing_leg_losing_rosie_hangs_up_and_returns_the_caller(client, store, twilio, monkeypatch):
    from rinq.integrations.watson import ai_receptionist

    class Down:
        def __init__(self):
            self.client = SimpleNamespace(post=lambda *a, **k: (_ for _ in ()).throw(RuntimeError('down')))
    monkeypatch.setattr(ai_receptionist, 'WatsonAIReceptionist', Down)

    _start(client, store)
    _answer(client, _group(store), 'CAleg1')
    r = client.post('/api/voice/ai-relay-ended',
                    query_string={'briefing': '1', 'customer': CUSTOMER},
                    data={'CallSid': 'CAleg1', 'AccountSid': 'ACwatson', 'To': 'client:x',
                          'From': CALLER, 'SessionStatus': 'failed'})
    body = r.get_data(as_text=True)
    assert '<Hangup/>' in body and 'Record' not in body
    back = [kw for sid, kw in twilio.updates if sid == CUSTOMER]
    assert len(back) == 1 and 'resume=no_answer' in back[0]['url'] and 'test=1' in back[0]['url']


# ---------------------------------------------------------------------------
# Stuart down when the caller would go back to him (Derek 2026-12-02): never
# Twilio's "application error" - the trouble message and voicemail instead
# ---------------------------------------------------------------------------

def test_stuart_down_when_nobody_answers_sends_the_caller_to_the_fallback(client, store, twilio):
    _start(client, store)
    twilio.rosie_up = False
    _status(client, _group(store), 'CAleg1', 'no-answer')
    back = [kw for sid, kw in twilio.updates if sid == CUSTOMER]
    assert len(back) == 1 and '/api/voice/stuart-put-through/fallback?' in back[0]['url']
    assert 'rosie.test' not in back[0]['url']


def test_stuart_down_when_staff_answer_tells_them_and_moves_the_caller(client, store, twilio):
    _start(client, store)
    twilio.rosie_up = False
    body = _answer(client, _group(store), 'CAleg1')
    assert "Stuart isn't available" in body and '<Hangup/>' in body and 'briefing' not in body
    back = [kw for sid, kw in twilio.updates if sid == CUSTOMER]
    assert len(back) == 1 and '/stuart-put-through/fallback?' in back[0]['url']


def test_fallback_on_a_test_call_says_goodbye(client, store, twilio):
    r = client.post('/api/voice/stuart-put-through/fallback', query_string={'test': '1'},
                    data={'CallSid': CUSTOMER, 'From': CALLER, 'To': store.number, 'AccountSid': 'ACwatson'})
    body = r.get_data(as_text=True)
    assert 'lost its connection' in body and '<Hangup/>' in body


def test_fallback_on_a_real_call_plays_the_trouble_clip_then_voicemail(client, store, twilio):
    r = client.post('/api/voice/stuart-put-through/fallback', query_string={'test': '0', 'assistant': 'sophie'},
                    data={'CallSid': CUSTOMER, 'From': CALLER, 'To': store.number, 'AccountSid': 'ACwatson'})
    body = r.get_data(as_text=True)
    assert '<Play>' in body and ('<Record' in body or 'voicemail' in body.lower())
