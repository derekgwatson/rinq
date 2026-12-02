"""AI receptionist test line — extension 9000 on the extension directory.

Lets an admin hear the AI receptionist (bot-team's Rosie, "Stuart") as a
customer would, without switching it on for any real call flow:

    central number -> enter 9000 -> "enter the caller ID to pretend to be,
    then hash" -> Rosie, as the Shoalhaven store, in TEST mode

From outside, only a staff mobile (Tina's address book) may use it - anyone
else pressing 9000 hears "that extension is not valid" (2026-11-17: the line
was open to any caller, who could then hear another customer's details).

The typed-in number is looked up exactly as a real caller's would be (Clara
customer + Otto orders), so the test shows how much Rosie works out about who
is calling. Rosie is told ?test=1: it writes its summary but files no ticket
and emails no one — the typed-in number may be a real customer's.

ANSWER-FIRST (2026-10-26): Stuart answers at once with the store's own
welcome while the tester's Tina (playing the store's staff member, e.g. Phil)
rings for RING_SECONDS. Their phone screen shows the live transcript; if they
answer, the caller is moved off Stuart into a conference with them
(/voice/ai-takeover/*). The tester is found from the number they rang 9000
from (address book), so it rings the person testing, never a real store.

Registered via register(api_bp) at import time.
"""

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode
from xml.sax.saxutils import escape as xml_escape

from flask import jsonify, request, Response

from rinq.config import config
from rinq.database.db import get_db

try:
    from shared.auth.bot_api import api_or_session_auth as _session_or_api
except ImportError:
    from rinq.auth.decorators import api_or_session_auth as _session_or_api

logger = logging.getLogger(__name__)

AI_TEST_EXTENSION = '9000'

# The store Rosie plays on a test call (Shoalhaven is the pilot candidate)
AI_TEST_STORE = 'Shoalhaven'

VOICE = 'Polly.Olivia-Neural'

# How long the staff member's phone rings while Stuart talks
RING_SECONDS = 30

TAKEOVER_PREFIX = 'aitake_'

# Per-tenant bot_settings flag: an unanswered extension goes to Stuart, who
# takes a message for that person. Default OFF (Derek 2026-10-28: "have it
# ready, just not switched on"). Toggled at /admin/settings.
EXTENSION_AI_KEY = 'extension_no_answer_ai'


def extension_ai_enabled(db) -> bool:
    try:
        return db.get_bot_setting(EXTENSION_AI_KEY, '0') == '1'
    except Exception as e:
        logger.warning(f"Could not read {EXTENSION_AI_KEY} - treating as off: {e}")
        return False

# Stuart's own voice (ElevenLabs, recorded 2026-10-27): "Sorry about that, I'm
# having a bit of trouble on my end. Please leave your name and number after
# the tone, and someone from the team will call you back." Static audio is
# not in git (gotcha 4) - it lives in rinq/static on the server.
# Sophie's is the same words in her voice (ElevenLabs 5GZaeOOG7yqLdoTRsaa6,
# 2026-11-27). Rosie puts ?assistant=sophie on the relay-ended URL when she is
# the one talking; anything else (or nothing) is Stuart.
TROUBLE_CLIPS = {
    'stuart': 'stuart_lost_connection.mp3',
    'sophie': 'sophie_lost_connection.mp3',
}
STUART_TROUBLE_CLIP = TROUBLE_CLIPS['stuart']


def trouble_clip(assistant: str | None) -> str:
    return TROUBLE_CLIPS.get((assistant or '').lower(), STUART_TROUBLE_CLIP)


def _twiml(*lines: str) -> Response:
    body = '\n'.join(['<?xml version="1.0" encoding="UTF-8"?>', '<Response>', *lines, '</Response>'])
    return Response(body, mimetype='application/xml')


def rosie_answer_url() -> str | None:
    """Rosie's answer webhook — from the AI receptionist integration when one is
    configured, else straight from WATSON_ROSIE_URL (the watson tenant runs with
    RINQ_INTEGRATIONS=none, so the integration isn't loaded)."""
    from rinq.integrations import get_ai_receptionist
    ai = get_ai_receptionist()
    url = ai.get_answer_url() if ai else None
    if url:
        return url
    # The env URL is Watson's own receptionist (bot-team's Rosie) - never hand
    # another tenant's callers to it (gotcha 1: no global config for tenant
    # things)
    from rinq.tenant.context import get_current_tenant
    if (get_current_tenant() or {}).get('id') != 'watson':
        return None
    base = (os.environ.get('ROSIE_WEBHOOK_URL') or os.environ.get('WATSON_ROSIE_URL') or '').rstrip('/')
    return f"{base}/api/voice/answer" if base else None


def rosie_down_twiml(form, test, assistant):
    """What a caller hears when Stuart can't carry on (Rosie unreachable):
    one "trouble on my end" message in the voice they were hearing, then the
    store's voicemail - or, on a test call, a polite goodbye. `form` is
    Twilio's for the CALLER's call (CallSid, To, From)."""
    if test == '1':
        return _twiml(f'    <Say voice="{VOICE}">Sorry, the AI receptionist test line lost its '
                      f'connection. Goodbye.</Say>', '    <Hangup/>')
    from rinq.api.routes import _go_to_voicemail
    db = get_db()
    call_sid = form.get('CallSid', '')
    called, caller = form.get('To', ''), form.get('From', '')
    routing = db.get_call_routing(called) or {}
    db.update_call_log(call_sid, {'status': 'voicemail'})
    db.log_activity(action="ai_relay_fallback", target=called,
                    details=f"From: {caller}, Rosie unavailable - sent to voicemail",
                    performed_by="twilio")
    # One message, in the voice the caller was already hearing (Stuart or
    # Sophie), then the tone - no switch of voice and no second greeting
    clip = f"{config.webhook_base_url}/static/{trouble_clip(assistant)}"
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', '<Response>',
             f'    <Play>{xml_escape(clip)}</Play>']
    return _go_to_voicemail(parts, routing.get('call_flow'), called, caller, call_sid, db,
                            routing, reason='no_answer', prompt_given=True)


def rosie_is_up() -> bool:
    """Is Stuart answering? Checked just before a call is handed to him - a
    redirect to a Rosie that is restarting (every bot-team deploy) gives the
    caller Twilio's "application error". Two-second budget."""
    answer = rosie_answer_url()
    if not answer:
        return False
    try:
        import requests
        return requests.get(answer.rsplit('/api/', 1)[0] + '/health', timeout=2).ok
    except Exception as e:
        logger.warning(f"AI receptionist health check failed: {e}")
        return False


# What Twilio puts in From for a withheld caller ID
WITHHELD = 'anonymous'


def prompt_twiml(called_number: str, from_number: str, internal: bool = False) -> Response:
    """Ask for the caller ID to pretend to be. Called from voice_extension_dial,
    and from voice_outbound when 9000 is dialled from Tina or a desk phone
    (internal=True: nobody to ring for a takeover). Pressing hash alone
    tests as a withheld caller."""
    start_url = (
        f"{config.webhook_base_url}/api/voice/ai-test/start"
        f"?called={quote(called_number, safe='')}&from={quote(from_number, safe='')}"
    )
    return _twiml(
        f'    <Gather numDigits="12" finishOnKey="#" timeout="15" action="{xml_escape(start_url)}" method="POST">',
        f'        <Say voice="{VOICE}">AI receptionist test. Enter the phone number you want to pretend '
        f'to be calling from, then press hash. Or just press hash to call as a withheld number.</Say>',
        '    </Gather>',
        # No number typed (hash alone, or silence - Twilio can't tell them
        # apart): test as a withheld caller
        f'    <Redirect method="POST">{xml_escape(start_url)}</Redirect>',
    )


def is_staff_mobile(db, number: str) -> bool:
    """Is this caller a staff member's mobile (Tina's address book, synced
    nightly from Peter)? The only test of who may use 9000 from OUTSIDE the
    phone system - a withheld or unknown number never may, because the test
    line lets the caller pick which customer Stuart believes they are.
    (From Tina or a desk phone the caller is already a logged-in staff member.)"""
    if not number or not number.startswith('+') or not number[1:].isdigit():
        return False
    try:
        return bool(db.get_address_book_by_mobile(number))
    except Exception as e:
        logger.warning(f"AI test: staff lookup failed for {number} - refusing: {e}")
        return False


# "Pretend it's..." (Derek 2026-11-26): the test line plays a chosen store at
# a chosen moment, so a closure or after-hours call can be heard before the
# day - e.g. Batemans Bay at 10am on the Christmas party Friday. Set on
# Admin -> Settings; it ends by itself after PRETEND_MINUTES so it can't be
# left on. Only the 9000 line ever reads it - real calls never do.
PRETEND_KEY = 'ai_test_pretend'
PRETEND_MINUTES = 60


def _store_routing(db, store: str) -> dict | None:
    """The routing (call flow + schedule) of the store's call flow, found by
    its name, or None."""
    for phone in db.get_phone_numbers() or []:
        routing = db.get_call_routing(phone.get('phone_number')) or {}
        flow = routing.get('call_flow') or {}
        if (flow.get('name') or '').strip().lower() == (store or '').strip().lower():
            return routing
    return None


def test_stores(db) -> list[str]:
    """The stores the test line can play: every call flow on a phone number
    that has opening hours."""
    names = set()
    try:
        for phone in db.get_phone_numbers() or []:
            routing = db.get_call_routing(phone.get('phone_number')) or {}
            flow = routing.get('call_flow') or {}
            if flow.get('name') and routing.get('schedule'):
                names.add(flow['name'].strip())
    except Exception as e:
        logger.warning(f"AI test: couldn't list the stores: {e}")
    return sorted(names)


def get_pretend(db, now_utc: datetime | None = None) -> dict | None:
    """The test line's "Pretend it's..." while it lasts: {'store', 'at'
    (the store's local time, 'YYYY-MM-DDTHH:MM'), 'until' (UTC)}. None when
    it isn't set, has run out, or can't be read."""
    try:
        raw = db.get_bot_setting(PRETEND_KEY, '')
        if not raw:
            return None
        fake = json.loads(raw)
        datetime.strptime(fake['at'], '%Y-%m-%dT%H:%M')
        until = datetime.fromisoformat(fake['until'])
        if (now_utc or datetime.now(timezone.utc)) >= until or not fake.get('store'):
            return None
        return fake
    except Exception as e:
        logger.warning(f"AI test: couldn't read the pretend time - using the real time: {e}")
        return None


def set_pretend(db, store: str, at: str, by: str, now_utc: datetime | None = None) -> dict:
    """Start pretending. at is 'YYYY-MM-DDTHH:MM' (what a datetime-local box
    sends). Raises ValueError for an unknown store or a time that won't read."""
    if store not in test_stores(db):
        raise ValueError(f"{store!r} isn't one of the stores")
    datetime.strptime(at, '%Y-%m-%dT%H:%M')
    until = (now_utc or datetime.now(timezone.utc)) + timedelta(minutes=PRETEND_MINUTES)
    fake = {'store': store, 'at': at, 'until': until.isoformat()}
    db.set_bot_setting(PRETEND_KEY, json.dumps(fake), by)
    return fake


def clear_pretend(db, by: str) -> None:
    db.set_bot_setting(PRETEND_KEY, '', by)


def spoken_pretend(fake: dict) -> str:
    """'Batemans Bay, Friday 27 November at 10am' - said at the start of a
    pretend test call, so the tester knows what they're hearing."""
    at = datetime.strptime(fake['at'], '%Y-%m-%dT%H:%M')
    time_text = f"{at.hour % 12 or 12}{f':{at.minute:02d}' if at.minute else ''}{'am' if at.hour < 12 else 'pm'}"
    return f"{fake['store']}, {at:%A} {at.day} {at:%B} at {time_text}"


def store_welcome(db, store: str = AI_TEST_STORE) -> str:
    """The store's own welcome greeting, for Stuart to say: its call flow's
    typed welcome (as a real call), else a greeting named after the store."""
    try:
        routing = _store_routing(db, store) or {}
        greeting_id = (routing.get('call_flow') or {}).get('greeting_audio_id')
        greeting = db.get_audio_file(greeting_id) if greeting_id else None
        if greeting and (greeting.get('tts_text') or '').strip():
            return greeting['tts_text'].strip()
        for f in db.get_audio_files(file_type='greeting') or []:
            if store.lower() in (f.get('name') or '').lower() and f.get('tts_text'):
                return f['tts_text'].strip()
    except Exception as e:
        logger.warning(f"AI test: couldn't read the {store} welcome: {e}")
    return ''


def test_store_closed(db, store: str = AI_TEST_STORE, at: datetime | None = None) -> dict | None:
    """Is the test store closed right now, by its own schedule (holidays
    included)? Then the test call plays out as an after-hours one - Stuart
    says the store's closed and nobody is rung (Derek 2026-11-18: after hours
    the test line greeted "I'll help while I grab someone"). Returns the
    closed status, or None when open or the schedule can't be found.
    at: the pretend moment (naive store-local time), else now."""
    from rinq.api.schedule import check_business_status
    try:
        routing = _store_routing(db, store)
        if not routing or not routing.get('schedule'):
            return None
        status = check_business_status(routing['schedule'], at=at)
        return None if status.get('is_open') else status
    except Exception as e:
        logger.warning(f"AI test: couldn't read {store}'s hours - testing as open: {e}")
    return None


def ring_for_takeover(staff: dict, customer_sid: str, show_as: str, db) -> None:
    """Ring the staff member's Tina (browser) for RING_SECONDS while Stuart
    talks. Answering runs /voice/ai-takeover/answer, which moves the caller
    over. The ring leg shows the caller's (pretend) number, so the banner
    names the customer."""
    from rinq.api.identity import email_to_browser_identity
    from rinq.services.twilio_service import get_twilio_service, start_twilio_thread

    base_url = config.webhook_base_url
    room = f"{TAKEOVER_PREFIX}{customer_sid}"
    answer_url = f"{base_url}/api/voice/ai-takeover/answer?" + urlencode({
        'customer': customer_sid, 'room': room,
        'email': staff['email'], 'name': staff.get('name') or '',
    })
    to = f"client:{email_to_browser_identity(staff['email'])}"

    def ring():
        try:
            call = get_twilio_service().client.calls.create(
                to=to, from_=show_as, url=answer_url, method='POST', timeout=RING_SECONDS)
            db.store_ring_attempts(room, [call.sid], 'ai_takeover')
            logger.info(f"AI test: ringing {staff['email']} for takeover of {customer_sid}: {call.sid}")
        except Exception as e:
            logger.warning(f"AI test: couldn't ring {staff['email']}: {e}")

    start_twilio_thread(ring)


def takeover_room_for(call_sid: str, db) -> str | None:
    """The takeover room a staff call leg belongs to - from its ring attempt
    while ringing, then from the conference it joined (ring attempts are
    purged after 10 minutes)."""
    meta = db.get_ring_attempt_metadata(call_sid) if call_sid else None
    room = (meta or {}).get('group_key')
    if not room:
        participant = db.get_participant_by_sid(call_sid) if call_sid else None
        room = (participant or {}).get('conference_name')
    return room if room and room.startswith(TAKEOVER_PREFIX) else None


def register(bp):

    @bp.route('/voice/ai-test/start', methods=['POST'])
    def voice_ai_test_start():
        """Hand the call to Rosie in test mode, as the typed-in caller ID.

        No auth required - Twilio calls this directly.
        """
        from rinq.services.phone import ensure_plus, to_e164
        from rinq.services.caller_enrichment import get_enrichment_service

        digits = (request.form.get('Digits') or '').strip()
        call_sid = request.form.get('CallSid', '')
        called_number = ensure_plus(request.args.get('called', '').strip())
        own_number = ensure_plus(request.args.get('from', '').strip())
        # Nothing typed = a withheld caller, shaped as Twilio sends one. To
        # test as yourself, type your own number.
        pretend = to_e164(digits) if digits else WITHHELD

        answer_url = rosie_answer_url()
        if not answer_url:
            logger.error("AI test: no Rosie URL configured (WATSON_ROSIE_URL)")
            return _twiml(f'    <Say voice="{VOICE}">The AI receptionist isn\'t set up on this system.</Say>',
                          '    <Hangup/>')

        if not rosie_is_up():
            logger.error("AI test: Rosie is not answering - not handing the call over")
            return _twiml(f'    <Say voice="{VOICE}">The AI receptionist is restarting. '
                          f'Please try again in a minute.</Say>', '    <Hangup/>')

        db = get_db()

        # Look the pretend caller up exactly as a real inbound call would be
        try:
            caller_info = get_enrichment_service().enrich_caller(pretend) or {}
        except Exception as e:
            logger.warning(f"AI test: enrichment failed for {pretend}: {e}")
            caller_info = {}

        # "Pretend it's..." - a chosen store at a chosen moment (Admin -> Settings)
        fake = get_pretend(db)
        store = fake['store'] if fake else AI_TEST_STORE
        fake_at = datetime.strptime(fake['at'], '%Y-%m-%dT%H:%M') if fake else None

        params = {
            'call_sid': call_sid,
            'caller_number': pretend,
            'called_number': called_number,
            'queue_name': store,
            'test': '1',
        }
        if fake:
            # Stuart takes the time from here for the whole call
            params['pretend_now'] = fake['at']
        # No customer name/email/orders in the URL - it lands in web server
        # and Twilio request logs. Rosie looks the caller up itself (Clara).

        # Answer-first: Stuart says the store's own welcome, and the person
        # testing (found by the number they rang from) is rung as the store
        welcome = store_welcome(db, store)
        if welcome:
            params['welcome'] = welcome
        closed = test_store_closed(db, store, fake_at)
        if closed:
            from rinq.api.schedule import closure_for_stuart, next_open_for_stuart
            params['reason'] = 'closed'
            params['next_open'] = next_open_for_stuart(closed.get('next_open'))
            params.update(closure_for_stuart(closed.get('matched_holiday')))
        tester = None
        try:
            tester = db.get_address_book_by_mobile(own_number) if own_number and not closed else None
        except Exception as e:
            logger.warning(f"AI test: tester lookup failed for {own_number}: {e}")
        if tester and tester.get('email'):
            params['ringing'] = '1'
            ring_for_takeover(tester, call_sid, pretend, db)

        # call_type tells the call-status callback to tell Rosie the call ended,
        # which is what makes Rosie write its summary
        db.update_call_log(call_sid, {'call_type': 'ai_receptionist', 'status': 'ai_answered'})

        # Rosie has no Twilio account of its own — record from here (best-effort)
        try:
            from rinq.services.recording_service import recording_service
            recording_service.start_recording(call_sid)
        except Exception as e:
            logger.warning(f"AI test: couldn't start recording for {call_sid}: {e}")

        db.log_activity(
            action="ai_test_call",
            target=called_number,
            details=f"From: {own_number}, pretending to be: {pretend}, "
                    f"customer: {caller_info.get('customer_name') or 'not found'}",
            performed_by="twilio"
        )

        found = caller_info.get('customer_name')
        if fake:
            say = f"Pretending it's {spoken_pretend(fake)}. "
        else:
            say = ""
        if pretend == WITHHELD:
            say += "Test call from a withheld number. Connecting you to the receptionist."
        elif found:
            say += f"Test call as {found}. Connecting you to the receptionist."
        else:
            say += "That number isn't a known customer. Connecting you to the receptionist."
        return _twiml(
            f'    <Say voice="{VOICE}">{xml_escape(say)}</Say>',
            f'    <Redirect method="POST">{xml_escape(answer_url + "?" + urlencode(params))}</Redirect>',
        )

    @bp.route('/voice/ai-relay-ended', methods=['POST'])
    def voice_ai_relay_ended():
        """Twilio asks what next when Stuart's live connection ends.

        Normally Rosie answers (hang up after a goodbye, or carry on turn by
        turn), so Tina just passes the question on. But if Rosie is down - a
        restart mid-call is what drops the connection in the first place -
        the caller must not hear Twilio's "application error": they go to the
        store's voicemail instead (a test call just ends politely).

        No auth required - Twilio calls this directly.
        """
        form = request.form.to_dict()
        call_sid = form.get('CallSid', '')
        try:
            from rinq.integrations.watson.ai_receptionist import WatsonAIReceptionist
            resp = WatsonAIReceptionist().client.post('/api/voice/relay-ended', data=form, timeout=8)
            if resp.ok and '<Response' in resp.text:
                return Response(resp.text, mimetype='application/xml')
            logger.error(f"AI relay ended for {call_sid}: Rosie answered HTTP {resp.status_code}")
        except Exception as e:
            logger.error(f"AI relay ended for {call_sid}: Rosie unreachable ({e})")

        if request.args.get('briefing') == '1':
            # A staff member's briefing leg (Stuart putting a caller through,
            # stuart_put_through_routes.py): never their voicemail. End their
            # leg; the waiting caller goes back to Stuart as if nobody answered.
            from rinq.api.stuart_put_through_routes import return_from_failed_briefing
            customer = request.args.get('customer', '')
            if customer:
                sent = return_from_failed_briefing(customer, request.args.get('test'),
                                                   request.args.get('assistant'), get_db())
                logger.warning(f"AI relay ended for briefing leg {call_sid}: Rosie unavailable - "
                               f"caller {customer} {'sent back to Stuart' if sent else 'not moved'}")
            return _twiml('    <Hangup/>')

        if form.get('SessionStatus') == 'completed':
            return _twiml('    <Hangup/>')  # the caller hung up - nothing to rescue
        return rosie_down_twiml(form, request.args.get('test'), request.args.get('assistant'))

    @bp.route('/voice/stuart-handback', methods=['POST'])
    def voice_stuart_handback():
        """Stuart couldn't hear the caller (Rosie's relay: a call that never
        got going, still silent after a check-in, store open), or they asked
        to wait on hold for a person (reason=asked_to_wait) - put them
        back in their store's queue and ring the team again. If nobody
        answers this time, queue_leave sends them to voicemail, never back
        to Stuart (transfer_type 'stuart'). Derek, 2026-11-23, after
        Elizabeth (hard of hearing) hung up on Stuart's check-ins.

        Twilio fetches this from Rosie's <Redirect> - signature-checked by the
        middleware like every /api/voice/ webhook.
        """
        from rinq.api.routes import (_ring_agents_for_queue, _build_voicemail_twiml,
                                     _handle_closed_call)
        db = get_db()
        call_sid = request.form.get('CallSid', '')
        caller, called = request.form.get('From', ''), request.form.get('To', '')
        try:
            queue = db.get_queue(int(request.args.get('queue_id', '')))
        except (TypeError, ValueError):
            queue = None
        if not queue:
            logger.error(f"Stuart hand-back for {call_sid}: no such queue "
                         f"{request.args.get('queue_id')!r} - voicemail")
            return _build_voicemail_twiml(None, call_sid, from_number=caller)

        why = ("they asked to wait for the team" if request.args.get('reason') == 'asked_to_wait'
               else "Rosie couldn't hear them")

        # The call reached Stuart while the store was open, but closing time
        # may have passed since. Then nobody is coming - don't make them wait
        # out the queue first: the store's after-hours voicemail, as a call
        # arriving now would get (never Stuart again - he just handed back).
        closed = _closed_now(db, called)
        if closed:
            routing, status = closed
            db.log_activity(action="stuart_handback", target=f"queue_{queue['id']}",
                            details=f"From: {caller} - {why}, store closed now: voicemail",
                            performed_by="twilio")
            logger.info(f"Stuart hand-back: {call_sid} - store closed since, voicemail")
            return _handle_closed_call(
                ['<?xml version="1.0" encoding="UTF-8"?>', '<Response>'],
                routing.get('call_flow'), routing.get('schedule'), status.get('matched_holiday'),
                called, caller, call_sid, db, routing,
                next_open=status.get('next_open'), voicemail_only=True)

        db.requeue_call(call_sid, queue['id'], queue.get('name'), caller, called,
                        transferred_by='stuart', transfer_type='stuart')
        db.log_activity(action="stuart_handback", target=f"queue_{queue['id']}",
                        details=f"From: {caller} - {why}, back to {queue.get('name')}",
                        performed_by="twilio")
        logger.info(f"Stuart hand-back: {call_sid} back to queue {queue['id']} ({queue.get('name')})")

        base_url = config.webhook_base_url
        wait_url = f"{base_url}/api/voice/queue/{queue['id']}/wait"
        leave_url = f"{base_url}/api/voice/queue/{queue['id']}/leave"
        # The row exists, so queue_wait won't ring anyone - ring the store here
        # (as the showroom transfer does). No one to ring = voicemail.
        _ring_agents_for_queue(queue['id'], queue.get('name'), caller, called, call_sid,
                               base_url=base_url)
        queue_name = f"queue_{queue['id']}"
        return _twiml(f'    <Enqueue waitUrl="{xml_escape(wait_url)}" waitUrlMethod="POST" '
                      f'action="{xml_escape(leave_url)}">{xml_escape(queue_name)}</Enqueue>')

    def _closed_now(db, called):
        """(routing, status) if the store this number rings is closed right
        now; None if open, or if its hours can't be read (then the hand-back
        goes ahead as it always has)."""
        from rinq.api.schedule import check_business_status
        try:
            routing = db.get_call_routing(called)
            if not routing or not routing.get('call_flow') or not routing.get('schedule'):
                return None
            status = check_business_status(routing['schedule'])
        except Exception as e:
            logger.warning(f"Stuart hand-back: couldn't check opening hours for {called}: {e}")
            return None
        return None if status.get('is_open') else (routing, status)

    @bp.route('/voice/ai-takeover/answer', methods=['POST'])
    def voice_ai_takeover_answer():
        """The staff member answered while Stuart was talking: move the caller
        off Stuart into a conference with them, then join it.

        No auth required - Twilio calls this directly.
        """
        from rinq.services.twilio_service import get_twilio_service

        customer = request.args.get('customer', '')
        room = request.args.get('room', '')
        email = request.args.get('email', '')
        name = request.args.get('name', '')
        first = (name.split() or ['the team'])[0]
        base = config.webhook_base_url
        db = get_db()

        if not room.startswith(TAKEOVER_PREFIX) or room != f"{TAKEOVER_PREFIX}{customer}":
            return _twiml('    <Hangup/>')
        try:
            get_twilio_service().client.calls(customer).update(
                url=f"{base}/api/voice/ai-takeover/customer-join?"
                    + urlencode({'room': room, 'name': first}),
                method='POST')
        except Exception as e:
            logger.warning(f"AI takeover: couldn't move {customer} (hung up?): {e}")
            return _twiml(f'    <Say voice="{VOICE}">Sorry, that caller has already hung up.</Say>',
                          '    <Hangup/>')

        db.update_call_log(customer, {'agent_email': email, 'status': 'answered',
                                      'answered_at': 'CURRENT_TIMESTAMP'})
        db.log_activity(action="ai_takeover", target=customer,
                        details=f"{email} took over from the AI receptionist", performed_by="twilio")
        _tell_rosie_handover(customer, name)

        join = f"{base}/api/voice/conference/join?" + urlencode({'room': room, 'role': 'agent'})
        return _twiml(f'    <Redirect method="POST">{xml_escape(join)}</Redirect>')

    @bp.route('/voice/ai-takeover/customer-join', methods=['POST'])
    def voice_ai_takeover_customer_join():
        """The caller's side of a takeover: a one-line heads-up in Tina's voice,
        then into the room with the staff member.

        No auth required - Twilio calls this directly.
        """
        from rinq.api.callback_routes import _speak
        room = request.args.get('room', '')
        name = request.args.get('name', '') or 'someone from the team'
        join = f"{config.webhook_base_url}/api/voice/conference/join?" + urlencode(
            {'room': room, 'role': 'caller'})
        return _twiml(_speak(f"{name} has just picked up. Putting you through now."),
                      f'    <Redirect method="POST">{xml_escape(join)}</Redirect>')

    @bp.route('/ai-transcript', methods=['GET'])
    @_session_or_api
    def ai_transcript():
        """Live transcript of Stuart's conversation, for the staff member's
        phone screen while it rings and after they take over.

        ?call_sid= is the staff member's own leg (the browser's CallSid).
        """
        db = get_db()
        customer = request.args.get('customer', '')
        if customer:
            # Following a call after its ring stopped - only an AI-answered call
            if db.get_call_log_field(customer, 'call_type') != 'ai_receptionist':
                return jsonify({'found': False})
        else:
            room = takeover_room_for(request.args.get('call_sid', ''), db)
            if not room:
                # Not an AI call: the phone page stops asking (ai=False)
                return jsonify({'found': False, 'ai': False})
            customer = room[len(TAKEOVER_PREFIX):]
        try:
            from rinq.integrations.watson.ai_receptionist import WatsonAIReceptionist
            resp = WatsonAIReceptionist().client.get(
                f"/api/conversations/by-call/{quote(customer, safe='')}", timeout=4)
            if resp.ok:
                data = resp.json()
                data['customer_sid'] = customer
                # Still with Stuart = still takeable (not answered, not over)
                data['takeable'] = bool(data.get('found')) and \
                    db.get_call_log_field(customer, 'status') == 'ai_answered'
                return jsonify(data)
        except Exception as e:
            logger.debug(f"AI transcript fetch failed: {e}")
        return jsonify({'found': False})

    @bp.route('/ai-takeover/claim', methods=['POST'])
    @_session_or_api
    def ai_takeover_claim():
        """'Take this call' after the ring has stopped: ring the person asking
        again, straight away, so they can pick up where Stuart is."""
        from rinq.services.auth import get_current_user
        data = request.get_json(silent=True) or {}
        customer = data.get('customer', '')
        db = get_db()
        if db.get_call_log_field(customer, 'call_type') != 'ai_receptionist' or \
                db.get_call_log_field(customer, 'status') != 'ai_answered':
            return jsonify({'success': False, 'error': 'That caller is no longer with Rosie.'}), 409
        user = get_current_user()
        if not user or not getattr(user, 'email', None):
            return jsonify({'success': False, 'error': 'Not signed in'}), 401
        staff = {'email': user.email, 'name': getattr(user, 'name', None) or ''}
        show_as = data.get('caller_number') or db.get_call_log_field(customer, 'from_number') or ''
        ring_for_takeover(staff, customer, show_as, db)
        db.log_activity(action="ai_takeover_claim", target=customer,
                        details=f"{user.email} asked to take over", performed_by=user.email)
        return jsonify({'success': True})


def _tell_rosie_handover(call_sid: str, name: str) -> None:
    """Best effort: note in Stuart's transcript that a person took over, so
    his summary says so."""
    try:
        from rinq.integrations.watson.ai_receptionist import WatsonAIReceptionist
        WatsonAIReceptionist().client.post('/api/voice/handover',
                                           json={'call_sid': call_sid, 'name': name}, timeout=3)
    except Exception as e:
        logger.debug(f"AI takeover: couldn't tell Rosie about {call_sid}: {e}")

