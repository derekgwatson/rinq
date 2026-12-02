"""Stuart puts a caller through to a named staff member.

A caller asks Stuart (bot-team's Rosie) for someone by name. Stuart's live
session ends and Rosie <Redirect>s the call here. Tina then:

1. holds the caller in conference stuart_pt_<CallSid> with hold music, and
   rings every device the staff member has (services/person_devices.py) for
   RING_SECONDS - a mobile is screened ("press 1") so its voicemail can never
   take the call;
2. the first device to answer is handed to Rosie (/api/voice/briefing), where
   Stuart briefs the staff member out loud;
3. Rosie sends that leg back to /stuart-put-through/staff-done with
   outcome=connect (the staff member joins the caller's room) or decline;
4. a decline, nobody answering, or the staff member hanging up mid-briefing
   (Rosie calls /api/stuart/put-through/return) sends the CALLER back to
   Rosie's answer URL with ?resume=<outcome>, where Stuart picks the
   conversation up again and tells them.

Only the 9000 test line uses this for now (Rosie only offers it there).

First-to-answer and "every leg failed, once" reuse the transfer ring-group
tables (migration 082) under keys "stuart_pt:<customer>:<hex>". The group is
also how connect / decline / return / the caller hanging up each happen at
most once: resolve_transfer_ring_group_once() closes it for the first.

Registered via register(api_bp) at import time.
"""

import logging
import uuid
from urllib.parse import quote, urlencode
from xml.sax.saxutils import escape as xml_escape

from flask import jsonify, request, Response

from rinq.config import config
from rinq.database.db import get_db
from rinq.services.person_devices import person_ring_targets, mobile_screen_url
from rinq.services.twilio_service import get_twilio_service, start_twilio_thread
from rinq.auth.decorators import bot_tenant
try:
    from shared.auth.bot_api import api_or_session_auth
except ImportError:
    from rinq.auth.decorators import api_or_session_auth

logger = logging.getLogger(__name__)

ROOM_PREFIX = 'stuart_pt_'
GROUP_PREFIX = 'stuart_pt:'
RING_SECONDS = 25
SCREEN_LABEL = 'Stuart has a caller for you'
VOICE = 'Polly.Olivia-Neural'
TERMINAL = ('completed', 'busy', 'no-answer', 'failed', 'canceled')
RETURN_OUTCOMES = ('declined', 'no_answer')


def _twiml(*lines: str) -> Response:
    body = '\n'.join(['<?xml version="1.0" encoding="UTF-8"?>', '<Response>', *lines, '</Response>'])
    return Response(body, mimetype='application/xml')


def _caller_gone() -> Response:
    return _twiml(f'    <Say voice="{VOICE}">Sorry, the caller has hung up.</Say>', '    <Hangup/>')


# ---------------------------------------------------------------------------
# Who Stuart may put through, per store
# ---------------------------------------------------------------------------

def _display_name(email: str, db) -> str:
    user = db.get_user_by_email(email)
    if user and (user.get('friendly_name') or '').strip():
        return user['friendly_name'].strip()
    name = db.get_address_book_name_by_email(email)
    if name:
        return name.strip()
    return email.split('@')[0].replace('.', ' ').replace('_', ' ').title()


def put_through_staff(db, store: str) -> list[dict]:
    """Everyone in the store's queue(s) - members and managers - who is an
    active staff member and hasn't been opted out on Admin -> Staff."""
    wanted = (store or '').strip().lower()
    if not wanted:
        return []
    queue_ids = []
    for flow in db.get_call_flows() or []:
        if (flow.get('name') or '').strip().lower() == wanted and flow.get('open_queue_id'):
            if flow['open_queue_id'] not in queue_ids:
                queue_ids.append(flow['open_queue_id'])

    emails = []
    for queue_id in queue_ids:
        for row in (db.get_queue_members(queue_id) or []) + (db.get_queue_managers(queue_id) or []):
            email = (row.get('user_email') or '').strip().lower()
            if email and email not in emails:
                emails.append(email)

    staff = []
    for email in emails:
        ext = db.get_staff_extension(email)
        if not ext or not ext.get('is_active') or not ext.get('stuart_put_through', 1):
            continue
        staff.append({'email': email, 'name': _display_name(email, db)})
    return staff


# ---------------------------------------------------------------------------
# Rosie URLs
# ---------------------------------------------------------------------------

def rosie_resume_url(customer: str, outcome: str, test: str, assistant: str) -> str | None:
    """Rosie's answer URL, told to re-open its conversation for this call."""
    from rinq.api.ai_test_routes import rosie_answer_url
    answer = rosie_answer_url()
    if not answer:
        return None
    return answer + '?' + urlencode({'call_sid': customer, 'test': test or '0',
                                     'assistant': assistant or 'stuart', 'resume': outcome})


def rosie_briefing_url(customer: str, email: str, name: str, test: str, assistant: str) -> str | None:
    from rinq.api.ai_test_routes import rosie_answer_url
    answer = rosie_answer_url()
    if not answer:
        return None
    base = answer.rsplit('/api/', 1)[0]
    return f"{base}/api/voice/briefing?" + urlencode({
        'customer': customer, 'email': email, 'name': name,
        'test': test or '0', 'assistant': assistant or 'stuart'})


def customer_on_call(customer: str, db=None) -> bool:
    """Is the caller's call still in progress? Twilio's word for it; if
    Twilio can't be asked, our call log (no end time yet)."""
    try:
        call = get_twilio_service().client.calls(customer).fetch()
        return getattr(call, 'status', None) == 'in-progress'
    except Exception as e:
        logger.warning(f"Stuart put-through: couldn't fetch {customer} from Twilio: {e}")
    try:
        db = db or get_db()
        return not db.get_call_log_field(customer, 'ended_at')
    except Exception:
        return False


def fallback_url(test: str, assistant: str) -> str:
    """Where a held caller goes when Stuart is down: the same "trouble on my
    end" message and voicemail as any Stuart caller (rosie_down_twiml)."""
    return (f"{config.webhook_base_url}/api/voice/stuart-put-through/fallback?"
            + urlencode({'test': test or '0', 'assistant': assistant or 'stuart'}))


def send_customer_back(customer: str, outcome: str, test: str, assistant: str) -> bool:
    """Move the caller back to Stuart, who tells them how it went - unless
    Stuart is down (a bot-team deploy restarts him): then a redirect to him
    is Twilio's "application error", so they get the trouble message and the
    store's voicemail instead (Derek 2026-12-02)."""
    from rinq.api.ai_test_routes import rosie_is_up
    url = rosie_resume_url(customer, outcome, test, assistant)
    if url and not rosie_is_up():
        logger.warning(f"Stuart put-through: Stuart is down - {customer} to voicemail ({outcome})")
        url = fallback_url(test, assistant)
    if not url:
        logger.error(f"Stuart put-through: no Rosie URL - can't send {customer} back ({outcome})")
        return False
    try:
        get_twilio_service().client.calls(customer).update(url=url, method='POST')
        logger.info(f"Stuart put-through: {customer} back to Stuart ({outcome})")
        return True
    except Exception as e:
        logger.warning(f"Stuart put-through: couldn't send {customer} back to Stuart ({outcome}): {e}")
        return False


def _cancel_legs(sids: list[str]) -> None:
    for sid in sids:
        try:
            # A still-RINGING leg - the one case where ending a call by REST
            # is fine (gotcha 21 is about answered legs)
            get_twilio_service().client.calls(sid).update(status='completed')
        except Exception as e:
            logger.debug(f"Stuart put-through: couldn't cancel ring leg {sid}: {e}")


def cancel_for_customer(customer: str, db) -> list[str]:
    """The caller hung up: no one may take the put-through any more. Returns
    the legs still ringing, for the call-status handler to hang up."""
    group = db.get_latest_transfer_ring_group(customer, GROUP_PREFIX)
    if not group:
        return []
    db.resolve_transfer_ring_group_once(group['group_key'])
    return db.get_ringing_transfer_legs(group['group_key'])


def return_from_failed_briefing(customer: str, test: str, assistant: str, db) -> bool:
    """Rosie couldn't be reached for the staff member's briefing: the caller
    goes back to Stuart as if nobody answered (best effort, once)."""
    group = db.get_latest_transfer_ring_group(customer, GROUP_PREFIX)
    if group:
        if not db.resolve_transfer_ring_group_once(group['group_key']):
            return False
        ctx = group.get('context') or {}
        test = test or ctx.get('test')
        assistant = assistant or ctx.get('assistant')
    return send_customer_back(customer, 'no_answer', test, assistant)


def _pstn_caller_id(called: str) -> str | None:
    """A number the tenant owns, for the mobile leg (gotchas 3 and 38): the
    tenant default, else the number the caller rang if it's ours."""
    from rinq.tenant.context import get_twilio_config, get_current_tenant
    default = get_twilio_config('twilio_default_caller_id')
    if default:
        return default
    if called and called.startswith('+'):
        from rinq.database.master import get_master_db
        owner = get_master_db().get_tenant_for_number(called)
        if owner and owner.get('id') == (get_current_tenant() or {}).get('id'):
            return called
    return None


def register(bp):

    @bp.route('/stuart/put-through-staff', methods=['GET'])
    @api_or_session_auth
    def stuart_put_through_staff():
        """Who Stuart may put a caller through to at ?store=. Bot key only.
        {"staff": [{"email", "name"}]} - empty for an unknown store."""
        _, error = bot_tenant()
        if error:
            return error
        return jsonify({'staff': put_through_staff(get_db(), request.args.get('store', ''))})

    @bp.route('/stuart/put-through/return', methods=['POST'])
    @api_or_session_auth
    def stuart_put_through_return():
        """The staff member hung up mid-briefing (no TwiML can reach a dead
        leg), so Rosie asks for the caller back. Bot key only.
        ?customer=&outcome=declined|no_answer&test=&assistant=
        -> {"ok": bool, "reason": str}."""
        _, error = bot_tenant()
        if error:
            return error
        customer = request.args.get('customer', '').strip()
        outcome = request.args.get('outcome', '').strip()
        if not customer or outcome not in RETURN_OUTCOMES:
            return jsonify({'ok': False, 'reason': 'customer and outcome (declined|no_answer) are required'}), 400
        db = get_db()
        group = db.get_latest_transfer_ring_group(customer, GROUP_PREFIX)
        if group and not db.resolve_transfer_ring_group_once(group['group_key']):
            # Already connected, declined, sent back or hung up
            return jsonify({'ok': False, 'reason': 'already_resolved'})
        if not customer_on_call(customer, db):
            return jsonify({'ok': False, 'reason': 'caller_gone'})
        if not send_customer_back(customer, outcome, request.args.get('test', '0'),
                                  request.args.get('assistant', 'stuart')):
            return jsonify({'ok': False, 'reason': 'redirect_failed'})
        db.log_activity(action="stuart_put_through_return", target=customer,
                        details=f"Staff member left the briefing - caller back to Stuart ({outcome})",
                        performed_by="rosie")
        return jsonify({'ok': True, 'reason': 'returned'})

    @bp.route('/voice/stuart-put-through', methods=['POST'])
    def voice_stuart_put_through():
        """Rosie's <Redirect> for a caller who asked Stuart for someone: hold
        the caller and ring that person.

        Twilio fetches this - signature-checked by the middleware like every
        /api/voice/ webhook.
        """
        from rinq.services.sip import get_sip_domain

        customer = request.form.get('CallSid', '')
        caller = request.form.get('From', '')
        called = request.form.get('To', '')
        email = (request.args.get('email') or '').strip().lower()
        name = (request.args.get('name') or '').strip()
        test = request.args.get('test', '0')
        assistant = request.args.get('assistant', 'stuart')
        room = f"{ROOM_PREFIX}{customer}"

        db = get_db()
        base_url = config.webhook_base_url

        def back_to_stuart(why: str) -> Response:
            db.log_activity(action="stuart_put_through", target=customer,
                            details=f"{email or '?'}: {why} - back to Stuart", performed_by="twilio")
            url = rosie_resume_url(customer, 'no_answer', test, assistant)
            if not url:
                return _twiml(f'    <Say voice="{VOICE}">Sorry, no one is available. Goodbye.</Say>',
                              '    <Hangup/>')
            return _twiml(f'    <Redirect method="POST">{xml_escape(url)}</Redirect>')

        if not customer or not email:
            return back_to_stuart("no caller or no staff member")

        ext = db.get_staff_extension(email)
        if not ext or not ext.get('is_active') or not ext.get('stuart_put_through', 1):
            return back_to_stuart("not someone Stuart may put through")

        pstn_from = _pstn_caller_id(called)
        client_from = caller if caller.startswith('+') else pstn_from
        targets = person_ring_targets(email, db, get_sip_domain())
        if not pstn_from:
            targets = [t for t in targets if t.kind != 'mobile']
        if not client_from:
            targets = [t for t in targets if t.kind == 'mobile']
        if not targets:
            return back_to_stuart("nothing to ring")

        group_key = f"{GROUP_PREFIX}{customer}:{uuid.uuid4().hex[:8]}"
        # expected starts above any real leg count, so a leg dying while the
        # others are being placed can't read as "all failed" (migration 082)
        db.create_transfer_ring_group(group_key, customer, 99, {
            'kind': 'stuart_put_through', 'customer': customer, 'email': email,
            'name': name, 'room': room, 'test': test, 'assistant': assistant,
        })

        q = urlencode({'customer': customer, 'group': group_key})
        answer_path = f"/api/voice/stuart-put-through/staff-answer?{q}"
        status_url = f"{base_url}/api/voice/stuart-put-through/leg-status?{q}"

        def place_legs():
            # No flask.g in here (gotcha 2): db, base_url and the targets were
            # captured above; start_twilio_thread carries the Twilio account.
            placed = []
            for target in targets:
                if (db.get_transfer_ring_group(group_key) or {}).get('winner_sid'):
                    break
                if target.kind == 'mobile':
                    url = mobile_screen_url(base_url, answer_path, SCREEN_LABEL)
                    from_ = pstn_from
                else:
                    url = f"{base_url}{answer_path}"
                    from_ = client_from
                try:
                    call = get_twilio_service().client.calls.create(
                        to=target.to, from_=from_, url=url, method='POST',
                        timeout=RING_SECONDS, status_callback=status_url,
                        status_callback_event=['answered', 'completed'])
                except Exception as e:
                    logger.warning(f"Stuart put-through {customer}: couldn't ring {target.kind} "
                                   f"{target.to}: {e}")
                    continue
                placed.append(call.sid)
                try:
                    db.add_transfer_ring_leg(group_key, call.sid, target.kind, target.to)
                    if target.kind == 'sip':
                        db.stamp_sip_activity(email)
                        db.stamp_sip_ring_attempt(email)
                except Exception as e:
                    logger.warning(f"Stuart put-through {customer}: couldn't record leg {call.sid}: {e}")
                logger.info(f"Stuart put-through {customer}: ringing {target.kind} {target.to} "
                            f"as {call.sid} ({group_key})")

            all_failed = db.finalize_transfer_ring_group(group_key, len(placed))
            group = db.get_transfer_ring_group(group_key) or {}
            if group.get('winner_sid'):
                _cancel_legs([s for s in db.get_ringing_transfer_legs(group_key)
                              if s != group['winner_sid']])
            elif all_failed and not group.get('closed'):
                # Nothing rang, or every leg died before placing finished -
                # no status callback will report it
                logger.info(f"Stuart put-through {customer}: no device could be rung")
                send_customer_back(customer, 'no_answer', test, assistant)

        start_twilio_thread(place_legs)

        db.log_activity(action="stuart_put_through", target=customer,
                        details=f"Stuart putting {caller} through to {name or email} "
                                f"({len(targets)} device{'s' if len(targets) != 1 else ''})",
                        performed_by="twilio")

        join = f"{base_url}/api/voice/conference/join?" + urlencode({'room': room, 'role': 'caller'})
        return _twiml(f'    <Redirect method="POST">{xml_escape(join)}</Redirect>')

    @bp.route('/voice/stuart-put-through/fallback', methods=['POST'])
    def voice_stuart_put_through_fallback():
        """A held caller whose way back to Stuart is down (send_customer_back).

        Twilio fetches this for the CALLER's call - signature-checked by the
        middleware like every /api/voice/ webhook.
        """
        from rinq.api.ai_test_routes import rosie_down_twiml
        return rosie_down_twiml(request.form, request.args.get('test'), request.args.get('assistant'))

    @bp.route('/voice/stuart-put-through/staff-answer', methods=['POST'])
    def voice_stuart_put_through_staff_answer():
        """A staff device answered (a mobile after pressing 1): the first one
        takes it and is handed to Stuart for the briefing; any other hangs up.

        No auth required - Twilio calls this directly.
        """
        customer = request.args.get('customer', '')
        group_key = request.args.get('group', '')
        leg = request.values.get('CallSid', '')
        db = get_db()

        group = db.get_transfer_ring_group(group_key) if group_key.startswith(GROUP_PREFIX) else None
        if not group or group.get('original_call_sid') != customer or not leg:
            return _twiml('    <Hangup/>')

        if not db.claim_transfer_ring_group(group_key, leg):
            if (db.get_transfer_ring_group(group_key) or {}).get('winner_sid') != leg:
                logger.info(f"Stuart put-through {customer}: {leg} answered too late")
                return _twiml('    <Hangup/>')
            # Twilio re-asked for the winner's TwiML - carry on

        ringing = [s for s in db.get_ringing_transfer_legs(group_key) if s != leg]
        if ringing:
            start_twilio_thread(lambda: _cancel_legs(ringing))

        if not customer_on_call(customer, db):
            db.resolve_transfer_ring_group_once(group_key)
            return _caller_gone()

        ctx = group.get('context') or {}
        from rinq.api.ai_test_routes import rosie_is_up
        url = rosie_briefing_url(customer, ctx.get('email', ''), ctx.get('name', ''),
                                 ctx.get('test', '0'), ctx.get('assistant', 'stuart'))
        if url and not rosie_is_up():
            # Stuart went down while their phone rang: no briefing to give
            return_from_failed_briefing(customer, ctx.get('test'), ctx.get('assistant'), db)
            return _twiml(f'    <Say voice="{VOICE}">Sorry, Stuart isn\'t available right now. '
                          f'The caller is going to voicemail.</Say>', '    <Hangup/>')
        if not url:
            return_from_failed_briefing(customer, ctx.get('test'), ctx.get('assistant'), db)
            return _twiml(f'    <Say voice="{VOICE}">Sorry, Stuart isn\'t available.</Say>', '    <Hangup/>')

        db.log_activity(action="stuart_put_through_answered", target=customer,
                        details=f"{ctx.get('email')} answered - Stuart briefing them", performed_by="twilio")
        return _twiml(f'    <Redirect method="POST">{xml_escape(url)}</Redirect>')

    @bp.route('/voice/stuart-put-through/leg-status', methods=['POST'])
    def voice_stuart_put_through_leg_status():
        """Status callback for each ring leg. When every leg has died with
        nobody answering, the caller goes back to Stuart (once).

        The answered leg's own end is not handled here: mid-briefing Rosie
        asks for the caller back (/stuart/put-through/return), and after a
        connect the call is simply over.

        No auth required - Twilio calls this directly.
        """
        customer = request.args.get('customer', '')
        group_key = request.args.get('group', '')
        leg = request.form.get('CallSid', '')
        status = request.form.get('CallStatus', '')
        db = get_db()

        group = db.get_transfer_ring_group(group_key) if group_key.startswith(GROUP_PREFIX) else None
        if not group or group.get('original_call_sid') != customer or status not in TERMINAL:
            return Response('OK', status=200)
        if group.get('winner_sid') == leg:
            return Response('OK', status=200)

        all_failed = db.mark_transfer_ring_leg_dead(group_key, leg)
        if all_failed and not (db.get_transfer_ring_group(group_key) or {}).get('closed'):
            ctx = group.get('context') or {}
            logger.info(f"Stuart put-through {customer}: nobody answered ({status})")
            db.log_activity(action="stuart_put_through", target=customer,
                            details=f"{ctx.get('email')} didn't answer - back to Stuart",
                            performed_by="twilio")
            send_customer_back(customer, 'no_answer', ctx.get('test', '0'), ctx.get('assistant', 'stuart'))
        return Response('OK', status=200)

    @bp.route('/voice/stuart-put-through/staff-done', methods=['POST'])
    def voice_stuart_put_through_staff_done():
        """After Stuart's briefing, for the staff member's leg: connect (join
        the caller) or decline (the caller goes back to Stuart).

        No auth required - Twilio calls this directly.
        """
        outcome = request.args.get('outcome', '')
        customer = request.args.get('customer', '')
        room = request.args.get('room', '')
        leg = request.values.get('CallSid', '')
        db = get_db()

        if not customer or room != f"{ROOM_PREFIX}{customer}":
            return _twiml('    <Hangup/>')

        group = db.get_transfer_ring_group_for_leg(customer, leg) if leg else None
        if not group or not group['group_key'].startswith(GROUP_PREFIX):
            group = db.get_latest_transfer_ring_group(customer, GROUP_PREFIX)
        ctx = (group or {}).get('context') or {}
        first = db.resolve_transfer_ring_group_once(group['group_key']) if group else True

        if outcome == 'connect':
            if not customer_on_call(customer, db):
                return _caller_gone()
            email = ctx.get('email', '')
            if email:
                db.update_call_log(customer, {'agent_email': email, 'status': 'answered',
                                              'answered_at': 'CURRENT_TIMESTAMP'})
                leg_row = db.get_transfer_ring_leg(group['group_key'], leg) if group and leg else None
                if (leg_row or {}).get('kind') == 'mobile':
                    # conference/join can't name a bare mobile number - record
                    # who it is first, so the card and talk time are theirs
                    db.add_participant(room, leg, 'agent', name=ctx.get('name') or email, email=email)
            db.log_activity(action="stuart_put_through_connected", target=customer,
                            details=f"{email or '?'} took the call from Stuart", performed_by="twilio")
            join = f"{config.webhook_base_url}/api/voice/conference/join?" + urlencode(
                {'room': room, 'role': 'agent'})
            return _twiml(f'    <Redirect method="POST">{xml_escape(join)}</Redirect>')

        # decline (or anything unexpected): the caller goes back to Stuart
        if first:
            db.log_activity(action="stuart_put_through_declined", target=customer,
                            details=f"{ctx.get('email') or '?'} declined - back to Stuart",
                            performed_by="twilio")
            send_customer_back(customer, 'declined', ctx.get('test', '0'), ctx.get('assistant', 'stuart'))
        return _twiml('    <Hangup/>')
