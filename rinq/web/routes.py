"""
Web routes for Rinq (Cloud Phone System).

Provides dashboard for:
- Viewing and managing phone numbers
- Setting up forwarding
- Managing call flows, queues, and schedules
- Viewing activity log
"""

import json
import logging
from datetime import datetime, timezone
from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify, make_response, session

logger = logging.getLogger(__name__)

from rinq.services.auth import login_required, admin_required, manager_required, get_current_user
from rinq.services.twilio_service import get_twilio_service
from rinq.database.db import get_db, sip_reachability
from rinq.config import config
from rinq.tenant.context import get_twilio_config
from rinq.web.util import flash_error
try:
    from shared.config.ports import get_shared_css_context
except ImportError:
    def get_shared_css_context():
        return {'shared_css_url': None}

web_bp = Blueprint('web', __name__, template_folder='templates')

# Audio type definitions — used by admin_audio page and TTS generation
AUDIO_TYPE_DEFS = [
    {'value': 'greeting', 'label': 'Greeting', 'category': 'Call Flow', 'per_flow': True,
     'description': 'Plays when a call first comes in — assigned per call flow',
     'default_text': 'Welcome to Watson Blinds and Awnings. Your call is important to us.'},
    {'value': 'closed', 'label': 'Closed Message', 'category': 'Call Flow', 'per_flow': True,
     'description': 'Plays outside business hours — assigned per call flow',
     'default_text': 'We are currently closed. Our hours are Monday to Friday, 8am to 5pm.'},
    {'value': 'voicemail', 'label': 'Voicemail Prompt', 'category': 'Call Flow', 'per_flow': True,
     'description': 'Before recording — assigned per voicemail destination',
     'default_text': 'Please leave a brief message with your name and phone number and we\'ll get back to you.'},
    {'value': 'hold_music', 'label': 'Hold Music', 'category': 'Queue', 'per_flow': True,
     'description': 'Loops while waiting in a queue — assigned per queue',
     'default_text': ''},
    {'value': 'queue_welcome_vm_cb', 'label': 'Queue Welcome (VM + Callback)', 'category': 'Queue',
     'description': 'Announces both escape options while waiting in queue',
     'default_text': 'Press 1 at any time to leave a voicemail, or press 2 to request a callback instead of waiting.'},
    {'value': 'queue_welcome_vm', 'label': 'Queue Welcome (VM Only)', 'category': 'Queue',
     'description': 'Announces voicemail option while waiting in queue',
     'default_text': 'Press 1 at any time to leave a voicemail instead of waiting.'},
    {'value': 'queue_welcome_cb', 'label': 'Queue Welcome (CB Only)', 'category': 'Queue',
     'description': 'Announces callback option while waiting in queue',
     'default_text': 'Press 2 at any time to request a callback instead of waiting.'},
    {'value': 'callback_reminder', 'label': 'Callback Reminder', 'category': 'Queue',
     'description': 'Short reminder about callback option between announcements',
     'default_text': 'Press 2 to request a callback. We\'ll call you back without losing your place in line.'},
    {'value': 'voicemail_escape', 'label': 'Voicemail Escape', 'category': 'Queue Exit',
     'description': 'Plays after caller presses 1, right before the recording tone',
     'default_text': 'No problem. Please leave your message after the tone and we\'ll get back to you as soon as possible.'},
    {'value': 'callback_confirm', 'label': 'Callback Confirm', 'category': 'Queue Exit',
     'description': 'Plays after caller presses 2, before hanging up',
     'default_text': 'No problem. We have your number and someone will call you back shortly. Goodbye.'},
    {'value': 'queue_no_agents', 'label': 'Queue No Agents', 'category': 'Queue Exit',
     'description': 'Plays when queue times out or no agents available, before voicemail',
     'default_text': 'Sorry, our team is unable to take your call right now. Please leave a message after the tone.'},
    {'value': 'ext_prompt', 'label': 'Extension Prompt', 'category': 'Extension',
     'description': 'Auto-attendant prompt to enter an extension number',
     'default_text': 'Please enter the extension of the person you are trying to reach.'},
    {'value': 'ext_unavailable', 'label': 'Extension Unavailable', 'category': 'Extension',
     'description': 'Plays when dialled extension doesn\'t answer or is on DND',
     'default_text': 'Sorry, that extension is not available right now. Please try again later.'},
    {'value': 'reopen_prefix', 'label': 'Reopen Prefix', 'category': 'Reopen',
     'description': 'Played before the day and time — e.g. "We reopen"',
     'default_text': 'We reopen'},
    {'value': 'reopen_day_tomorrow', 'label': 'Tomorrow', 'category': 'Reopen',
     'description': 'Day snippet for "tomorrow"', 'default_text': 'tomorrow'},
    {'value': 'reopen_day_later_today', 'label': 'Later Today', 'category': 'Reopen',
     'description': 'Day snippet for "later today"', 'default_text': 'later today'},
    {'value': 'reopen_day_monday', 'label': 'Monday', 'category': 'Reopen',
     'description': 'Day snippet', 'default_text': 'Monday'},
    {'value': 'reopen_day_tuesday', 'label': 'Tuesday', 'category': 'Reopen',
     'description': 'Day snippet', 'default_text': 'Tuesday'},
    {'value': 'reopen_day_wednesday', 'label': 'Wednesday', 'category': 'Reopen',
     'description': 'Day snippet', 'default_text': 'Wednesday'},
    {'value': 'reopen_day_thursday', 'label': 'Thursday', 'category': 'Reopen',
     'description': 'Day snippet', 'default_text': 'Thursday'},
    {'value': 'reopen_day_friday', 'label': 'Friday', 'category': 'Reopen',
     'description': 'Day snippet', 'default_text': 'Friday'},
    {'value': 'reopen_day_saturday', 'label': 'Saturday', 'category': 'Reopen',
     'description': 'Day snippet', 'default_text': 'Saturday'},
    {'value': 'reopen_day_sunday', 'label': 'Sunday', 'category': 'Reopen',
     'description': 'Day snippet', 'default_text': 'Sunday'},
    {'value': 'reopen_time_0830', 'label': 'at 8:30 AM', 'category': 'Reopen',
     'description': 'Time snippet for 8:30 AM opening', 'default_text': 'at 8 30 AY EM'},
    {'value': 'reopen_time_0900', 'label': 'at 9:00 AM', 'category': 'Reopen',
     'description': 'Time snippet for 9:00 AM opening', 'default_text': 'at 9 AY EM'},
]


def _audit_tag(user):
    """Build an audit performer tag from a logged-in user."""
    return f"session:{user.email}"


@web_bp.context_processor
def utility_processor():
    """Add utility functions and config to templates."""
    ctx = get_shared_css_context()
    ctx['config'] = config

    # Active nav based on path
    path = request.path
    if path.startswith('/admin/visualizer'):
        ctx['active_nav'] = 'visualizer'
    elif path.startswith('/admin'):
        ctx['active_nav'] = 'admin'
    elif path.startswith('/activity'):
        ctx['active_nav'] = 'activity'
    elif path.startswith('/recordings'):
        ctx['active_nav'] = 'recordings'
    elif path.startswith('/reports'):
        ctx['active_nav'] = 'reports'
    elif path.startswith('/my-devices'):
        ctx['active_nav'] = 'my_devices'
    elif path.startswith('/my-desk-phone'):
        ctx['active_nav'] = 'my_desk_phone'
    elif path.startswith('/desk-phones'):
        ctx['active_nav'] = 'desk_phones'
    elif path.startswith('/setup'):
        ctx['active_nav'] = 'setup'
    elif path.startswith('/live'):
        ctx['active_nav'] = 'live'
    elif path.startswith('/phone'):
        ctx['active_nav'] = 'phone'
    elif path == '/':
        ctx['active_nav'] = 'home'
    else:
        ctx['active_nav'] = None

    def time_ago(dt_str):
        """Get human-readable relative time string."""
        if not dt_str:
            return 'Never'
        try:
            if isinstance(dt_str, str):
                # Handle SQLite format: "2024-01-15 10:30:00" or ISO "2024-01-15T10:30:00"
                dt_str_clean = dt_str.replace('T', ' ')[:19]
                dt = datetime.strptime(dt_str_clean, '%Y-%m-%d %H:%M:%S')
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt_str
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)

            delta = datetime.now(timezone.utc) - dt
            seconds = delta.total_seconds()

            if seconds < 60:
                return 'Just now'
            elif seconds < 3600:
                minutes = int(seconds / 60)
                return f'{minutes} min{"s" if minutes != 1 else ""} ago'
            elif seconds < 86400:
                hours = int(seconds / 3600)
                return f'{hours} hour{"s" if hours != 1 else ""} ago'
            elif seconds < 604800:
                days = int(seconds / 86400)
                return f'{days} day{"s" if days != 1 else ""} ago'
            else:
                return dt.strftime('%Y-%m-%d')
        except (ValueError, AttributeError, TypeError):
            return str(dt_str)[:16] if dt_str else 'Never'

    ctx['time_ago'] = time_ago
    from rinq.tenant.context import get_current_tenant
    tenant = get_current_tenant()
    if tenant:
        ctx['softphone_enabled'] = bool(
            get_twilio_config('twilio_api_key') and get_twilio_config('twilio_api_secret') and get_twilio_config('twilio_twiml_app_sid')
        )
    else:
        ctx['softphone_enabled'] = False

    return ctx


def _get_browser_identity(user):
    """Get the browser identity for a user (matches token generation)."""
    return user.email.replace('@', '_at_').replace('.', '_')


@web_bp.route('/manifest.json')
def manifest():
    """Dynamic PWA manifest — uses the tenant's product_name so the pinned
    app on a Chromebox/desktop shows the tenant brand (e.g. "Tina Phone"),
    not the default "Rinq Phone"."""
    from flask import g
    tenant = getattr(g, 'tenant', None)
    product_name = (tenant.get('product_name') if tenant and tenant.get('product_name')
                    else config.product_name)
    manifest_data = {
        "name": f"{product_name} Phone",
        "short_name": product_name,
        "description": config.description,
        "start_url": "/phone",
        "scope": "/phone",
        "display": "standalone",
        "background_color": "#2c3e50",
        "theme_color": "#e74c3c",
        "icons": [
            {"src": "/static/phone-icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/phone-icon-512.png", "sizes": "512x512", "type": "image/png"}
        ]
    }
    response = make_response(jsonify(manifest_data))
    response.headers['Content-Type'] = 'application/manifest+json'
    return response


@web_bp.route('/')
def index():
    """Landing page (rinq.cc, unauthenticated) or user dashboard."""
    if not session.get('user_id'):
        # Show landing page only on the SaaS domain
        host = request.host.split(':')[0].lower()
        if host in ('rinq.cc', 'localhost', '127.0.0.1'):
            return render_template('landing.html', now=datetime.now())
        # Other domains (e.g. tina.watsonblinds.com.au) go straight to login
        return redirect(url_for('standalone_auth.login'))

    service = get_twilio_service()
    user = get_current_user()

    if not service.is_configured:
        return render_template('setup_required.html',
                             current_user=user)

    db = get_db()

    # Get or create staff extension
    staff_ext = db.get_or_create_staff_extension(user.email, f'session:{user.email}')

    # Get user's queue memberships
    my_queues = db.get_user_queue_memberships(user.email)
    my_queue_ids = {q['queue_id'] for q in my_queues}

    # Get available self-service queues
    available_queues = db.get_self_service_queues()

    # Get phone assignments (for making calls)
    assignments = db.get_assignments_for_user(user.email)

    # Extension directory dial-in number (from bot settings)
    ext_directory_number = db.get_bot_setting('extension_directory_number')

    return render_template('index.html',
                         staff_ext=staff_ext,
                         my_queues=my_queues,
                         my_queue_ids=my_queue_ids,
                         available_queues=available_queues,
                         assignments=assignments,
                         ext_directory_number=ext_directory_number,
                         current_user=user,
                         my_voicemail=_my_voicemail(db, user.email),
                         **_my_call_settings(db, user.email, staff_ext))


def _my_voicemail(db, email):
    """The owner's personal voicemail card, or None (everyone else)."""
    from rinq.web.personal_voicemail_routes import my_voicemail_context
    try:
        return my_voicemail_context(db, email)
    except Exception as e:
        logger.exception(f"My voicemail card failed for {email}: {e}")
        return None


def _my_call_settings(db, email: str, staff_ext) -> dict:
    """Caller ID choices, what rings and which shared phone the user is on.

    Shown in the Settings card on the home page (it used to be the separate
    My Devices / My settings page, which staff couldn't find).
    """
    # Available caller IDs (owned numbers + verified caller IDs)
    callable_numbers = [{'phone_number': n['phone_number'], 'friendly_name': n.get('friendly_name'), 'section': n.get('section')}
                        for n in db.get_phone_numbers() if n.get('section')]
    for vcid in db.get_verified_caller_ids(active_only=True):
        callable_numbers.append({
            'phone_number': vcid['phone_number'],
            'friendly_name': vcid['friendly_name'],
            'section': vcid.get('section'),
        })

    shared_phone = db.get_desk_phone_for_staff(email)
    if shared_phone:
        shared_phone = next((p['friendly_name'] or p['username']
                             for p in db.get_shared_desk_phones()
                             if p['username'] == shared_phone), shared_phone)

    return {
        'callable_numbers': callable_numbers,
        'ring_settings': db.get_user_ring_settings(email),
        'shared_phone': shared_phone,
        'personal_login': db.get_user_by_email(email),
        'sip_status': sip_reachability(staff_ext or {}),
    }


def _settings_redirect():
    return redirect(url_for('web.index', _anchor='settings'))


@web_bp.route('/settings', methods=['POST'])
@login_required
def update_settings():
    """Update staff extension settings."""
    user = get_current_user()
    db = get_db()

    # Validate Australian mobile number if provided
    forward_to = request.form.get('forward_to', '').strip()
    if forward_to:
        from rinq.services.phone import normalize_au_mobile, is_valid_au_mobile
        forward_to = normalize_au_mobile(forward_to)
        if not forward_to or not is_valid_au_mobile(forward_to):
            flash('Invalid mobile number. Must be an Australian mobile (04XX XXX XXX).', 'error')
            return redirect(url_for('web.index'))
    else:
        forward_to = None

    # Handle extension number change
    new_extension = request.form.get('extension', '').strip()
    if new_extension:
        staff_ext = db.get_staff_extension(user.email)
        if staff_ext and new_extension != staff_ext['extension']:
            result = db.set_extension_number(user.email, new_extension, f'session:{user.email}')
            if not result['success']:
                flash(result['error'], 'error')
                return redirect(url_for('web.index'))

    data = {
        'forward_to': forward_to,
        'forward_mode': request.form.get('forward_mode', 'always'),
        'hide_mobile': request.form.get('hide_mobile') == '1',
    }

    db.update_staff_extension(user.email, data, f'session:{user.email}')
    flash('Settings updated.', 'success')
    return redirect(url_for('web.index'))


@web_bp.route('/queue/<int:queue_id>/toggle', methods=['POST'])
@login_required
def toggle_queue(queue_id):
    """Toggle membership in a self-service queue."""
    user = get_current_user()
    db = get_db()

    # Verify queue allows self-service
    queue = db.get_queue(queue_id)
    if not queue or not queue.get('allow_self_service'):
        flash('This queue does not allow self-service membership.', 'error')
        return redirect(url_for('web.index'))

    is_member = db.toggle_queue_membership(queue_id, user.email, f'session:{user.email}')

    if is_member:
        flash(f'You have joined the {queue["name"]} queue.', 'success')
    else:
        flash(f'You have left the {queue["name"]} queue.', 'success')

    return redirect(url_for('web.index'))


@web_bp.route('/admin')
@admin_required
def admin():
    """Admin dashboard - tiles linking to admin sub-pages."""
    service = get_twilio_service()
    user = get_current_user()

    if not service.is_configured:
        return render_template('setup_required.html', current_user=user)

    db = get_db()

    # Get counts for tiles
    phone_numbers = service.get_phone_numbers()
    account_info = service.get_account_info()

    # Surfaced on the Storage tile so a filling disk is visible from the
    # admin index, not only once someone opens the page.
    try:
        from rinq.services.recording_service import recording_service
        disk_percent = recording_service.get_storage_overview()['disk_percent']
    except Exception as e:
        logger.warning(f"Could not read disk usage for admin tile: {e}")
        disk_percent = None

    return render_template('admin.html',
                         disk_percent=disk_percent,
                         phone_numbers_count=len(phone_numbers),
                         verified_caller_ids_count=len(db.get_verified_caller_ids(active_only=False)),
                         queues=db.get_queues(),
                         call_flows=db.get_call_flows(),
                         voicemail_destinations=db.get_voicemail_destinations(),
                         schedules=db.get_schedules(),
                         audio_files=db.get_audio_files(),
                         holiday_templates=db.get_holiday_templates(),
                         account_info=account_info,
                         current_user=user)


@web_bp.route('/admin/test-runsheet')
@admin_required
def admin_test_runsheet():
    """Interactive test checklist for verifying phone system functionality."""
    user = get_current_user()
    return render_template('admin_test_runsheet.html', current_user=user)


@web_bp.route('/admin/staff')
@admin_required
def admin_staff():
    """Manage staff extensions and Rinq activation status."""
    user = get_current_user()
    db = get_db()

    # Sync from staff directory - create extensions for any active staff who don't have one
    try:
        from rinq.integrations import get_staff_directory
        staff_dir = get_staff_directory()
        peter_staff = staff_dir.get_active_staff() if staff_dir else []
        if peter_staff:
            from rinq.services.phone import normalize_au_mobile

            created = 0
            updated = 0
            forwarding_set = 0
            for staff in peter_staff:
                email = (staff.get('google_primary_email') or staff.get('work_email') or '').lower().strip()
                if not email:
                    continue
                peter_ext = staff.get('extension', '').strip()
                peter_mobile = normalize_au_mobile(staff.get('phone_mobile', ''))
                existing = db.get_staff_extension(email)
                if not existing:
                    db.create_staff_extension(email, 'system:sync', extension=peter_ext or None)
                    existing = db.get_staff_extension(email)
                    created += 1
                elif peter_ext and existing.get('extension') != peter_ext and existing.get('created_by') == 'system:sync':
                    result = db.set_extension_number(email, peter_ext, 'system:sync')
                    if result.get('success'):
                        updated += 1

                # Set mobile forwarding for sync-created staff who don't have it yet.
                # Never once a person has edited the row: a blank forward_to may be
                # a deliberate Remove, and refilling it from Peter undoes that.
                human_edited = ((existing or {}).get('updated_by') or '').startswith('session:')
                if existing and existing.get('created_by') == 'system:sync' and peter_mobile \
                        and not existing.get('forward_to') and not human_edited:
                    db.update_staff_extension(email, {
                        'forward_to': peter_mobile,
                        'forward_mode': 'always',
                    }, 'system:sync')
                    forwarding_set += 1

            msgs = []
            if created:
                msgs.append(f'{created} created')
            if updated:
                msgs.append(f'{updated} extensions updated')
            if forwarding_set:
                msgs.append(f'{forwarding_set} mobile forwarding set')
            if msgs:
                flash(f'Staff sync: {", ".join(msgs)}.', 'success')
    except Exception as e:
        logger.warning(f"Could not sync staff from Peter: {e}")

    # Who has left comes from Peter (Peter-backed tenants only) - see services/staff_status.py
    from flask import g
    from rinq.services.staff_status import sync_tenant_from_peter
    peter = sync_tenant_from_peter(db, getattr(g, 'tenant', None), updated_by='system:peter')
    if peter and peter.get('skipped'):
        flash(f"Couldn't check staff against Peter ({peter['skipped']}) - statuses unchanged.", 'warning')
    elif peter and peter.get('switched_off'):
        flash(f"Switched off {len(peter['switched_off'])} who aren't current in Peter: "
              f"{', '.join(e.split('@')[0] for e in peter['switched_off'])}", 'info')

    # Auto-activate staff with usage signals (won't touch anyone Peter says has left)
    auto_activated = db.auto_activate_staff()
    if auto_activated:
        names = [e.split('@')[0].replace('.', ' ').title() for e in auto_activated]
        flash(f'Auto-activated {len(auto_activated)} staff: {", ".join(names)}', 'info')

    # Auto-regenerate name audio for extensions with missing or stale audio
    try:
        from rinq.services.tts_service import generate_staff_name_audio
        all_exts = db.get_all_staff_extensions()
        audio_generated = 0
        audio_failed = 0
        for ext in all_exts:
            ext_email = ext.get('email', '')
            ext_user = db.get_user_by_email(ext_email)
            friendly_name = (ext_user.get('friendly_name') if ext_user else None) or ''
            if not friendly_name:
                continue
            # Check if audio is missing or name has changed
            if ext.get('name_audio_text') != friendly_name:
                result = generate_staff_name_audio(
                    ext_email, friendly_name, ext['extension'], 'system:sync'
                )
                if result.get('success'):
                    audio_generated += 1
                else:
                    audio_failed += 1
        if audio_generated:
            flash(f'Name audio: {audio_generated} generated.', 'info')
        if audio_failed:
            flash(f'Name audio: {audio_failed} failed (check TTS settings).', 'warning')
    except Exception as e:
        logger.warning(f"Name audio generation failed: {e}")

    extensions = db.get_all_staff_extensions()
    signals = db.get_staff_usage_signals()
    # Whose mobile is each forwarding number? Flags a forward to someone else's phone
    # (incl. private mobiles: a forward to your own personal phone is yours)
    mobile_owners = {e['mobile_e164']: e for e in db.get_address_book(include_unlisted=True)
                     if e.get('mobile_e164')}

    from rinq.services.staff_status import tenant_uses_peter
    return render_template('admin_staff.html',
                         extensions=extensions,
                         signals=signals,
                         mobile_owners=mobile_owners,
                         uses_peter=tenant_uses_peter(getattr(g, 'tenant', None)),
                         current_user=user)


@web_bp.route('/admin/staff/<email>/regenerate-audio', methods=['POST'])
@admin_required
def regenerate_staff_audio(email):
    """Regenerate name audio for a single staff member."""
    from rinq.services.tts_service import generate_staff_name_audio

    user = get_current_user()
    db = get_db()
    ext = db.get_staff_extension(email)
    if not ext:
        flash('Staff extension not found.', 'error')
        return redirect(url_for('web.admin_staff'))

    user_record = db.get_user_by_email(email)
    friendly_name = (user_record.get('friendly_name') if user_record else None) or ''
    if not friendly_name:
        flash('No friendly name set for this staff member.', 'error')
        return redirect(url_for('web.admin_staff'))

    result = generate_staff_name_audio(email, friendly_name, ext['extension'], f'session:{user.email}')
    if result.get('success'):
        flash(f'Name audio generated for {friendly_name}.', 'success')
    else:
        flash(f'Failed to generate audio: {result.get("error")}', 'error')

    return redirect(url_for('web.admin_staff'))


@web_bp.route('/admin/staff/regenerate-all-audio', methods=['POST'])
@admin_required
def regenerate_all_staff_audio():
    """Regenerate name audio for all staff extensions."""
    from rinq.services.tts_service import generate_staff_name_audio

    user = get_current_user()
    db = get_db()
    extensions = db.get_all_staff_extensions()

    generated = 0
    failed = 0
    skipped = 0
    for ext in extensions:
        ext_email = ext.get('email', '')
        user_record = db.get_user_by_email(ext_email)
        friendly_name = (user_record.get('friendly_name') if user_record else None) or ''
        if not friendly_name:
            skipped += 1
            continue
        result = generate_staff_name_audio(ext_email, friendly_name, ext['extension'], f'session:{user.email}')
        if result.get('success'):
            generated += 1
        else:
            failed += 1

    parts = []
    if generated:
        parts.append(f'{generated} generated')
    if failed:
        parts.append(f'{failed} failed')
    if skipped:
        parts.append(f'{skipped} skipped (no name)')
    flash(f'Name audio: {", ".join(parts)}.', 'success' if not failed else 'warning')

    return redirect(url_for('web.admin_staff'))


@web_bp.route('/admin/staff/<email>/extension', methods=['POST'])
@admin_required
def update_staff_extension(email):
    """Update a staff member's extension number."""
    user = get_current_user()
    db = get_db()
    new_ext = request.form.get('extension', '').strip()

    if not new_ext or not new_ext.isdigit():
        flash('Extension must be a number.', 'error')
        return redirect(url_for('web.admin_staff'))

    result = db.update_staff_extension_number(email, new_ext, f'session:{user.email}')
    if result.get('success'):
        flash(f'{email.split("@")[0]} extension updated to {new_ext}.', 'success')
    else:
        flash(result.get('error', 'Failed to update extension.'), 'error')
    return redirect(url_for('web.admin_staff'))


@web_bp.route('/admin/staff/<email>/forwarding', methods=['POST'])
@admin_required
def update_staff_forwarding(email):
    """Set or clear the mobile a staff member's calls forward to."""
    from rinq.services.phone import normalize_au_mobile, is_valid_au_mobile

    user = get_current_user()
    db = get_db()
    ext = db.get_staff_extension(email)
    if not ext:
        flash('Staff extension not found.', 'error')
        return redirect(url_for('web.admin_staff'))

    name = email.split('@')[0].replace('.', ' ').title()
    raw = request.form.get('forward_to', '').strip()
    forward_to = None
    if raw:
        forward_to = normalize_au_mobile(raw)
        if not forward_to or not is_valid_au_mobile(forward_to):
            flash('Invalid mobile number. Must be an Australian mobile (04XX XXX XXX).', 'error')
            return redirect(url_for('web.admin_staff'))

    old = ext.get('forward_to')
    if forward_to == old:
        return redirect(url_for('web.admin_staff'))

    db.update_staff_extension(email, {'forward_to': forward_to}, f'session:{user.email}')
    db.log_activity('staff_forwarding_updated', email.lower(),
                    f'Forward to: {old or "none"} -> {forward_to or "none"}',
                    f'session:{user.email}')
    if forward_to:
        flash(f'{name} now forwards to {raw}.', 'success')
    else:
        flash(f'{name} no longer forwards to a mobile.', 'success')
    return redirect(url_for('web.admin_staff'))


@web_bp.route('/admin/staff/<email>/reports-to', methods=['POST'])
@admin_required
def update_staff_reports_to(email):
    """Set who a staff member reports to."""
    user = get_current_user()
    db = get_db()
    reports_to = request.form.get('reports_to', '').strip() or None
    db.update_staff_reports_to(email, reports_to, f'session:{user.email}')
    name = email.split('@')[0].replace('.', ' ').title()
    if reports_to:
        mgr_name = reports_to.split('@')[0].replace('.', ' ').title()
        flash(f'{name} now reports to {mgr_name}.', 'success')
    else:
        flash(f'{name} reports-to cleared.', 'success')
    return redirect(url_for('web.admin_staff'))


@web_bp.route('/admin/staff/<email>/put-through', methods=['POST'])
@admin_required
def update_staff_put_through(email):
    """May Stuart put callers through to this person (migration 091)?"""
    user = get_current_user()
    db = get_db()
    # A hidden 0 goes first so an unticked box still posts something
    allowed = '1' in request.form.getlist('stuart_put_through')
    db.set_staff_put_through(email, allowed, f'session:{user.email}')
    name = email.split('@')[0].replace('.', ' ').title()
    if allowed:
        flash(f'Stuart can put callers through to {name}.', 'success')
    else:
        flash(f'Stuart will no longer put callers through to {name}.', 'success')
    return redirect(url_for('web.admin_staff'))


@web_bp.route('/admin/address')
@admin_required
def setup_address():
    """Set up business address for phone number purchases."""
    from flask import g
    address = None
    tenant = getattr(g, 'tenant', None)
    if tenant and tenant.get('twilio_address_sid'):
        try:
            service = get_twilio_service()
            addr = service.client.addresses(tenant['twilio_address_sid']).fetch()
            address = {
                'customer_name': addr.customer_name,
                'street': addr.street,
                'city': addr.city,
                'region': addr.region,
                'postal_code': addr.postal_code,
                'iso_country': addr.iso_country,
            }
        except Exception as e:
            logger.warning(f"Failed to fetch Twilio address {tenant['twilio_address_sid']}: {e}")
    return render_template('setup_address.html', address=address, current_user=get_current_user())


@web_bp.route('/admin/address', methods=['POST'])
@admin_required
def save_address():
    """Save business address to Twilio."""
    from flask import g
    from rinq.database.master import get_master_db

    tenant = getattr(g, 'tenant', None)
    if not tenant:
        flash('No tenant context', 'error')
        return redirect(url_for('web.setup_address'))

    service = get_twilio_service()
    try:
        # Create or update address in Twilio
        kwargs = {
            'friendly_name': request.form.get('customer_name', ''),
            'customer_name': request.form.get('customer_name', ''),
            'street': request.form.get('street', ''),
            'city': request.form.get('city', ''),
            'region': request.form.get('region', ''),
            'postal_code': request.form.get('postal_code', ''),
            'iso_country': request.form.get('iso_country', 'AU'),
        }

        if tenant.get('twilio_address_sid'):
            # Update existing
            service.client.addresses(tenant['twilio_address_sid']).update(**kwargs)
            flash('Address updated.', 'success')
        else:
            # Create new
            addr = service.client.addresses.create(**kwargs)
            master_db = get_master_db()
            master_db.update_tenant(tenant['id'], twilio_address_sid=addr.sid)
            flash('Address saved.', 'success')

    except Exception as e:
        flash_error(f'Failed to save address: {e}', e)

    return redirect(url_for('web.setup_address'))


@web_bp.route('/admin/get-number')
@admin_required
def get_number():
    """Search and purchase phone numbers."""
    from flask import g
    tenant = getattr(g, 'tenant', None)
    if not tenant or not tenant.get('twilio_address_sid'):
        flash('Please set up your business address before purchasing a number.', 'warning')
        return redirect(url_for('web.setup_address'))
    return render_template('get_number.html', current_user=get_current_user())


@web_bp.route('/admin/address-book')
@admin_required
def admin_address_book():
    """View and manage the tenant address book."""
    db = get_db()
    entries = db.get_address_book()
    return render_template('admin_address_book.html',
                           current_user=get_current_user(),
                           entries=entries)


@web_bp.route('/admin/phone-numbers')
@admin_required
def admin_phone_numbers():
    """Manage phone numbers and call flow assignments."""
    service = get_twilio_service()
    user = get_current_user()

    if not service.is_configured:
        return render_template('setup_required.html', current_user=user)

    phone_numbers = service.get_phone_numbers()
    db = get_db()

    # Get all queues and call flows
    queues = db.get_queues()
    call_flows = db.get_call_flows()

    # Load members for each queue
    for queue in queues:
        queue['members'] = db.get_queue_members(queue['id'])

    # Build lookup dicts
    queue_by_id = {q['id']: q for q in queues}
    call_flow_by_id = {cf['id']: cf for cf in call_flows}

    # Enrich each phone number with its routing info
    for number in phone_numbers:
        number['assignments'] = db.get_assignments_for_number(number['sid'])

        # Get call flow if assigned
        if number.get('call_flow_id'):
            number['call_flow'] = call_flow_by_id.get(number['call_flow_id'])
            if number['call_flow'] and number['call_flow'].get('open_queue_id'):
                number['queue'] = queue_by_id.get(number['call_flow']['open_queue_id'])
                if number['queue']:
                    number['queue']['members'] = db.get_queue_members(number['queue']['id'])

    # Fetch sections from staff directory for caller ID assignment
    sections = []
    peter_available = False
    from rinq.integrations import get_staff_directory
    staff_dir = get_staff_directory()
    if staff_dir:
        sections = staff_dir.get_sections()
        peter_available = bool(sections)

    # Get verified caller IDs for coverage check
    verified_caller_ids = db.get_verified_caller_ids(active_only=True)

    # Build caller ID coverage report
    covered_sections = {n.get('section') for n in phone_numbers if n.get('section')}
    covered_sections.update({v.get('section') for v in verified_caller_ids if v.get('section')})

    # Get all Rinq users and check coverage
    tina_users = db.get_all_staff_extensions()
    uncovered_users = []

    if peter_available and tina_users and staff_dir:
        try:
            for tina_user in tina_users:
                staff_data = staff_dir.get_staff_by_email(tina_user['email'])
                if staff_data:
                    user_section = staff_data.get('section')
                    if user_section and user_section not in covered_sections:
                        uncovered_users.append({
                            'email': tina_user['email'],
                            'extension': tina_user['extension'],
                            'section': user_section
                        })
        except Exception as e:
            logger.warning(f"Could not fetch user sections: {e}")

    # Get all active staff for assignment dropdown
    all_users = []
    if peter_available and staff_dir:
        try:
            for s in staff_dir.get_active_staff():
                email = (s.get('google_primary_email') or s.get('work_email') or s.get('email', '')).lower().strip()
                if email:
                    all_users.append({
                        'staff_email': email,
                        'friendly_name': s.get('name', email.split('@')[0]),
                    })
            all_users.sort(key=lambda u: u['friendly_name'])
        except Exception as e:
            logger.warning(f"Could not fetch staff for dropdown: {e}")
    if not all_users:
        # Use local staff extensions
        for ext in db.get_all_staff_extensions():
            if ext.get('is_active'):
                email = ext.get('email', '')
                user_rec = db.get_user_by_email(email) if email else None
                name = (user_rec.get('friendly_name') if user_rec else None) or email.split('@')[0].replace('.', ' ').title()
                all_users.append({'staff_email': email, 'friendly_name': name})
        all_users.sort(key=lambda u: u['friendly_name'])

    voicemail_destinations = db.get_voicemail_destinations()

    return render_template('admin_phone_numbers.html',
                         phone_numbers=phone_numbers,
                         call_flows=call_flows,
                         sections=sections,
                         peter_available=peter_available,
                         covered_sections=covered_sections,
                         uncovered_users=uncovered_users,
                         all_users=all_users,
                         voicemail_destinations=voicemail_destinations,
                         current_user=user)


@web_bp.route('/admin/caller-id-overview')
@admin_required
def admin_caller_id_overview():
    """Overview of which outbound caller ID each user would use."""
    user = get_current_user()
    db = get_db()

    # Bulk-fetch all data to avoid N+1 queries
    extensions = db.get_all_staff_extensions()
    active_extensions = [e for e in extensions if e.get('is_active')]
    users = db.get_users()
    all_assignments = db.get_assignments()
    phone_numbers = db.get_phone_numbers()
    verified_cids = db.get_verified_caller_ids(active_only=True)

    # Build lookups
    user_by_email = {u['staff_email']: u for u in users if u.get('staff_email')}
    phone_by_sid = {n['sid']: n for n in phone_numbers}
    phone_by_number = {n['phone_number']: n for n in phone_numbers}
    vcid_by_number = {v['phone_number']: v for v in verified_cids}

    # Group assignments by email
    assignments_by_email = {}
    for a in all_assignments:
        assignments_by_email.setdefault(a['staff_email'], []).append(a)

    # Bulk fetch sections from staff directory
    section_by_email = {}
    from rinq.integrations import get_staff_directory
    staff_dir = get_staff_directory()
    if staff_dir:
        try:
            for s in staff_dir.get_active_staff():
                if s.get('email') and s.get('section'):
                    section_by_email[s['email']] = s['section']
        except Exception as e:
            logger.warning(f"Could not fetch staff sections: {e}")

    # Phone numbers by section (for section-based matching)
    number_by_section = {}
    for n in phone_numbers:
        if n.get('section') and n['section'] not in number_by_section:
            number_by_section[n['section']] = n

    def _number_display(phone_number):
        """Get friendly display for a phone number.

        phone_numbers.friendly_name is usually just the number's own digits
        (Twilio seeds it that way), which reads as no name at all. Prefer a
        genuinely different label — the office names live in
        verified_caller_ids — and only fall back to the raw number.
        """
        if not phone_number:
            return None
        wanted = ''.join(c for c in phone_number if c.isdigit())

        def _label(row):
            if not row:
                return None
            name = (row.get('friendly_name') or '').strip()
            if not name or ''.join(c for c in name if c.isdigit()) == wanted:
                return None
            return name

        pn = phone_by_number.get(phone_number)
        vcid = vcid_by_number.get(phone_number)
        name = _label(pn) or _label(vcid) or phone_number
        section = (pn or {}).get('section') or (vcid or {}).get('section')
        return f"{name} ({section})" if section else name

    # Resolve caller ID for each active user
    staff = []
    for ext in sorted(active_extensions, key=lambda e: e.get('email', '')):
        email = ext['email']
        cred = user_by_email.get(email)
        user_assignments = assignments_by_email.get(email, [])

        caller_id = None
        source = 'none'

        # Priority 1: Manual default (from staff_extensions)
        if ext.get('default_caller_id'):
            caller_id = ext['default_caller_id']
            source = 'manual'

        # Priority 2: Direct assignment (can_make)
        if not caller_id:
            for a in user_assignments:
                if a.get('can_make'):
                    pn = phone_by_sid.get(a['phone_number_sid'])
                    if pn:
                        caller_id = pn['phone_number']
                        source = 'assigned'
                        break

        # Priority 3: Section-based
        if not caller_id:
            user_section = section_by_email.get(email)
            if user_section and user_section in number_by_section:
                caller_id = number_by_section[user_section]['phone_number']
                source = 'section'

        # Priority 4: Explicit tenant default only. No "first number we own"
        # fallback — see resolve_caller_id() for why sort order must not decide
        # this. Anyone left unresolved is flagged below so an admin can fix it
        # before the person tries to dial and gets refused.
        if not caller_id:
            tenant_default = get_twilio_config('twilio_default_caller_id')
            if tenant_default:
                caller_id = tenant_default
                source = 'default'

        source_labels = {
            'manual': 'Manual',
            'assigned': 'Assigned',
            'section': 'Section',
            'default': 'System Default',
            'none': 'Not set — outbound calls blocked',
        }

        # Build assigned numbers display list
        assigned_display = []
        for a in user_assignments:
            pn = phone_by_sid.get(a['phone_number_sid'])
            if pn:
                name = pn.get('friendly_name') or pn['phone_number']
                assigned_display.append(name)

        # Get name from SIP credential (friendly_name) or Peter section data
        name = None
        if cred:
            name = cred.get('friendly_name')
        if not name:
            name = email.split('@')[0].replace('.', ' ').title()

        staff.append({
            'name': name,
            'email': email,
            'manual_caller_id': ext.get('default_caller_id'),
            'caller_id': caller_id,
            'caller_id_display': _number_display(caller_id) if caller_id else None,
            'source': source,
            'source_label': source_labels[source],
            'unresolved': not caller_id,
            'assigned_numbers': assigned_display,
        })

    # Build caller ID options for dropdowns (owned numbers + verified caller IDs)
    caller_id_options = []
    for n in sorted(phone_numbers, key=lambda x: x.get('friendly_name') or x['phone_number']):
        label = n.get('friendly_name') or n['phone_number']
        if n.get('section'):
            label += f" ({n['section']})"
        caller_id_options.append({'value': n['phone_number'], 'label': label})
    for v in sorted(verified_cids, key=lambda x: x.get('friendly_name') or x['phone_number']):
        label = v.get('friendly_name') or v['phone_number']
        if v.get('section'):
            label += f" ({v['section']})"
        caller_id_options.append({'value': v['phone_number'], 'label': f"{label} [verified]"})

    return render_template('admin_caller_id_overview.html',
                         staff=staff,
                         caller_id_options=caller_id_options,
                         unresolved_count=sum(1 for s in staff if s['unresolved']),
                         tenant_default=get_twilio_config('twilio_default_caller_id'),
                         current_user=user)


@web_bp.route('/admin/caller-id-overview/save', methods=['POST'])
@admin_required
def admin_caller_id_save():
    """Bulk update manual caller IDs for users."""
    user = get_current_user()
    db = get_db()

    updated = 0
    for key, value in request.form.items():
        if not key.startswith('caller_id_'):
            continue
        email = key[len('caller_id_'):]
        new_caller_id = value.strip() or None

        # Check what the current value is to avoid unnecessary updates
        ext = db.get_staff_extension(email)
        if not ext:
            continue
        current = ext.get('default_caller_id')
        if new_caller_id == current:
            continue

        db.update_staff_extension_caller_id(
            email=email,
            caller_id=new_caller_id,
            updated_by=_audit_tag(user)
        )
        db.log_activity(
            action='caller_id_updated',
            target=email,
            details=f"Caller ID set to {new_caller_id or 'auto'}" +
                    (f" (was {current})" if current else ""),
            performed_by=_audit_tag(user)
        )
        updated += 1

    if updated:
        flash(f'Updated caller ID for {updated} user{"s" if updated != 1 else ""}.', 'success')
    else:
        flash('No changes to save.', 'info')

    return redirect(url_for('web.admin_caller_id_overview'))


@web_bp.route('/admin/verified-caller-ids')
@admin_required
def admin_verified_caller_ids():
    """Manage verified caller IDs."""
    user = get_current_user()
    db = get_db()

    verified_caller_ids = db.get_verified_caller_ids(active_only=False)

    # Fetch sections from staff directory
    from rinq.integrations import get_staff_directory
    staff_dir = get_staff_directory()
    sections = staff_dir.get_sections() if staff_dir else []

    return render_template('admin_verified_caller_ids.html',
                         verified_caller_ids=verified_caller_ids,
                         sections=sections,
                         current_user=user)


# =============================================================================
# Verified Caller ID Management
# =============================================================================

@web_bp.route('/admin/verified-caller-ids/add', methods=['POST'])
@admin_required
def add_verified_caller_id():
    """Add a new verified caller ID."""
    phone_number = request.form.get('phone_number', '').strip()
    friendly_name = request.form.get('friendly_name', '').strip()
    section = request.form.get('section', '').strip()
    notes = request.form.get('notes', '').strip()

    if not phone_number:
        flash("Phone number is required", "error")
        return redirect(url_for('web.admin_verified_caller_ids'))

    from rinq.services.phone import ensure_plus
    phone_number = ensure_plus(phone_number)

    user = get_current_user()
    db = get_db()

    try:
        db.add_verified_caller_id(
            phone_number=phone_number,
            friendly_name=friendly_name or None,
            section=section or None,
            notes=notes or None,
            created_by=_audit_tag(user)
        )
        db.log_activity(
            action="add_verified_caller_id",
            target=phone_number,
            details=f"Added verified caller ID: {friendly_name or phone_number}",
            performed_by=_audit_tag(user)
        )
        flash(f"Added verified caller ID: {friendly_name or phone_number}", "success")
    except Exception as e:
        if "UNIQUE constraint failed" in str(e):
            flash(f"Verified caller ID {phone_number} already exists", "error")
        else:
            flash_error(f"Failed to add verified caller ID: {e}", e)

    return redirect(url_for('web.admin_verified_caller_ids'))


@web_bp.route('/admin/verified-caller-ids/sync', methods=['POST'])
@admin_required
def sync_verified_caller_ids():
    """Sync verified caller IDs from Twilio."""
    user = get_current_user()
    twilio = get_twilio_service()

    result = twilio.sync_verified_caller_ids(performed_by=_audit_tag(user))

    if result.get("success"):
        flash(
            f"Synced {result['count']} verified caller IDs from Twilio "
            f"({result['added']} added, {result['updated']} updated, {result['deactivated']} deactivated)",
            "success"
        )
    else:
        flash(f"Failed to sync verified caller IDs: {result.get('error')}", "error")

    return redirect(url_for('web.admin_verified_caller_ids'))


@web_bp.route('/admin/verified-caller-ids/<path:phone_number>/update', methods=['POST'])
@admin_required
def update_verified_caller_id(phone_number):
    """Update a verified caller ID."""
    friendly_name = request.form.get('friendly_name', '').strip()
    section = request.form.get('section', '').strip()
    is_active = request.form.get('is_active') == '1'
    notes = request.form.get('notes', '').strip()

    user = get_current_user()
    db = get_db()

    try:
        db.update_verified_caller_id(
            phone_number=phone_number,
            friendly_name=friendly_name,
            section=section,
            is_active=is_active,
            notes=notes,
            updated_by=_audit_tag(user)
        )
        db.log_activity(
            action="update_verified_caller_id",
            target=phone_number,
            details=f"Updated verified caller ID: {'active' if is_active else 'inactive'}",
            performed_by=_audit_tag(user)
        )
        flash(f"Updated verified caller ID: {phone_number}", "success")
    except Exception as e:
        flash_error(f"Failed to update verified caller ID: {e}", e)

    return redirect(url_for('web.admin_verified_caller_ids'))


@web_bp.route('/admin/verified-caller-ids/<path:phone_number>/delete', methods=['POST'])
@admin_required
def delete_verified_caller_id(phone_number):
    """Delete a verified caller ID."""
    user = get_current_user()
    db = get_db()

    try:
        db.delete_verified_caller_id(phone_number)
        db.log_activity(
            action="delete_verified_caller_id",
            target=phone_number,
            details="Deleted verified caller ID",
            performed_by=_audit_tag(user)
        )
        flash(f"Deleted verified caller ID: {phone_number}", "success")
    except Exception as e:
        flash_error(f"Failed to delete verified caller ID: {e}", e)

    return redirect(url_for('web.admin_verified_caller_ids'))


@web_bp.route('/admin/templates')
@admin_required
def admin_templates():
    """Holiday templates management page."""
    user = get_current_user()
    db = get_db()

    holiday_templates = db.get_holiday_templates()
    schedules = db.get_schedules()

    return render_template('admin_templates.html',
                         holiday_templates=holiday_templates,
                         schedules=schedules,
                         current_user=user)


@web_bp.route('/admin/schedules')
@admin_required
def admin_schedules():
    """Schedules management page."""
    user = get_current_user()
    db = get_db()

    schedules = db.get_schedules()
    audio_files = db.get_audio_files()

    return render_template('admin_schedules.html',
                         schedules=schedules,
                         audio_files=audio_files,
                         current_user=user)


@web_bp.route('/admin/queues')
@manager_required
def admin_queues():
    """Queues management page."""
    import pytz
    from datetime import datetime as _dt
    from rinq.web.admin_queue_routes import _utc_to_local
    from rinq.api.routes import _ai_call_flow_for_queue

    user = get_current_user()
    db = get_db()

    queues = db.get_queues()
    _tz = pytz.timezone('Australia/Sydney')
    now_utc = _dt.now(pytz.utc).isoformat()
    for queue in queues:
        queue['members'] = db.get_queue_members(queue['id'])
        queue['managers'] = db.get_queue_managers(queue['id'])
        # Where an unanswered caller ends up, so the labels say Stuart, not voicemail
        queue['hands_to_ai'] = _ai_call_flow_for_queue(db, queue['id']) is not None
        queue['paused_from_local'] = _utc_to_local(queue.get('paused_from'))
        queue['paused_until_local'] = _utc_to_local(queue.get('paused_until'))
        pf, pu = queue.get('paused_from'), queue.get('paused_until')
        if pf:
            if now_utc < pf:
                queue['pause_status'] = 'scheduled'
            elif pu and now_utc > pu:
                queue['pause_status'] = 'expired'
            else:
                queue['pause_status'] = 'active'  # active or indefinite
        else:
            queue['pause_status'] = None

    # Get all staff who have logged into Rinq (have extensions)
    all_staff = db.get_all_staff_extensions()

    # Get audio files for hold music selection
    audio_files = db.get_audio_files()

    return render_template('admin_queues.html',
                         queues=queues,
                         all_staff=all_staff,
                         audio_files=audio_files,
                         current_user=user)


def _tts_style_of(rec) -> str:
    """The style dropdown value that matches how this audio was generated.

    ElevenLabs stores a stability figure, the other providers a speed; both
    map onto the same three-way Expressive / Balanced / Stable choice. An
    unreadable or absent setting falls back to Balanced rather than guessing.
    """
    import json as _json
    raw = rec.get('tts_settings')
    if not raw:
        return '0.5'
    try:
        settings = _json.loads(raw)
    except (TypeError, ValueError):
        return '0.5'
    if 'stability' in settings:
        try:
            stability = float(settings['stability'])
        except (TypeError, ValueError):
            return '0.5'
        # Snap to the nearest offered option — the dropdown only has three.
        return min(('0.3', '0.5', '0.7'), key=lambda v: abs(float(v) - stability))
    if 'speed' in settings:
        try:
            speed = float(settings['speed'])
        except (TypeError, ValueError):
            return '0.5'
        return '0.3' if speed < 0.95 else '0.7' if speed > 1.05 else '0.5'
    return '0.5'


@web_bp.route('/admin/audio')
@admin_required
def admin_audio():
    """Unified audio files management page — lists, uploads, and TTS generation."""
    from rinq.services.tts_service import get_tts_service

    user = get_current_user()
    db = get_db()
    tts = get_tts_service()

    audio_files = db.get_audio_files()

    # --- TTS voice settings ---
    settings = db.get_tts_settings()
    default_provider = settings.get('default_provider', 'elevenlabs')
    default_voice = settings.get('default_voice', 'cjVigY5qzO86Huf0OWal')

    current_voice_name = 'Not Set'
    if default_provider == 'elevenlabs' and tts.elevenlabs_available:
        voices = tts.get_elevenlabs_voices()
        voice_info = voices.get(default_voice, {})
        current_voice_name = voice_info.get('name', default_voice)
        if voice_info.get('accent'):
            current_voice_name += f" ({voice_info['accent']})"
    elif default_provider == 'cartesia' and tts.cartesia_available:
        voices = tts.get_cartesia_voices()
        voice_info = voices.get(default_voice, {})
        current_voice_name = voice_info.get('name', default_voice)
        if voice_info.get('gender'):
            current_voice_name += f" ({voice_info['gender'].capitalize()})"
    elif default_provider == 'google' and tts.google_available:
        voice_info = tts.GOOGLE_VOICES.get(default_voice, {})
        current_voice_name = voice_info.get('name', default_voice)
        if voice_info.get('gender'):
            current_voice_name += f" ({voice_info['gender']})"

    tts_available = tts.elevenlabs_available or tts.cartesia_available or tts.google_available

    import copy
    audio_type_defs = copy.deepcopy(AUDIO_TYPE_DEFS)

    # Enrich with recordings data
    for t in audio_type_defs:
        existing = [a for a in audio_files if a['file_type'] == t['value']]
        t['count'] = len(existing)
        t['has_recording'] = bool(existing)
        # Include full audio record data for all types
        t['recordings'] = [dict(a) for a in existing]
        # Re-recording reopens with the settings that produced the current
        # audio, so changing the words doesn't silently change the voice.
        for rec in t['recordings']:
            rec['style'] = _tts_style_of(rec)
            rec['can_re_record'] = bool(rec.get('tts_provider'))
        if t.get('per_flow'):
            t['existing_text'] = t['default_text']
        else:
            if existing and existing[0].get('tts_text'):
                t['existing_text'] = existing[0]['tts_text']
            else:
                t['existing_text'] = t['default_text']

    return render_template('admin_audio.html',
                         audio_type_defs=audio_type_defs,
                         tts_available=tts_available,
                         elevenlabs_available=tts.elevenlabs_available,
                         cartesia_available=tts.cartesia_available,
                         google_available=tts.google_available,
                         elevenlabs_voices=tts.get_elevenlabs_voices_grouped() if tts.elevenlabs_available else {},
                         cartesia_voices=tts.get_cartesia_voices_grouped() if tts.cartesia_available else {},
                         google_voices=tts.get_google_voices_grouped(),
                         default_provider=default_provider,
                         default_voice=default_voice,
                         current_voice_name=current_voice_name,
                         current_user=user)


@web_bp.route('/admin/call-flows')
@admin_required
def admin_call_flows():
    """Call flows management page."""
    user = get_current_user()
    db = get_db()

    call_flows = db.get_call_flows()
    queues = db.get_queues()
    schedules = db.get_schedules()
    voicemail_destinations = db.get_voicemail_destinations()

    # The audio dropdowns list ACTIVE files. A flow pointing at a deleted one
    # would therefore render as "None selected", and the next save of that
    # flow — for any unrelated reason — would write NULL and silently drop
    # the recording. So deleted-but-still-referenced files are added back to
    # the list, flagged, which keeps the value selected and makes the problem
    # visible instead of destructive. Nothing should reach this state now
    # that delete refuses while a flow is using a file; this is the net.
    audio_files = db.get_audio_files()
    orphaned_audio = db.get_referenced_inactive_audio()
    for a in orphaned_audio:
        a['is_orphaned'] = True
    audio_files = audio_files + orphaned_audio

    # Fetch ticket groups for voicemail destination dropdown
    from rinq.integrations import get_ticket_service
    tickets = get_ticket_service()
    ticket_groups = tickets.get_groups() if tickets else []

    return render_template('admin_call_flows.html',
                         orphaned_audio=orphaned_audio,
                         call_flows=call_flows,
                         queues=queues,
                         schedules=schedules,
                         audio_files=audio_files,
                         voicemail_destinations=voicemail_destinations,
                         ticket_groups=ticket_groups,
                         current_user=user)


@web_bp.route('/admin/visualizer')
@admin_required
def visualizer():
    """Visual flowchart of how calls are routed."""
    user = get_current_user()
    db = get_db()
    service = get_twilio_service()

    # Get all the data we need
    phone_numbers = service.get_phone_numbers()
    call_flows = db.get_call_flows()
    schedules = db.get_schedules()
    queues = db.get_queues()
    audio_files = db.get_audio_files()

    # Load members for each queue
    for queue in queues:
        queue['members'] = db.get_queue_members(queue['id'])

    # Parse business hours for each schedule
    for schedule in schedules:
        bh = schedule.get('business_hours')
        if bh:
            try:
                schedule['business_hours_parsed'] = json.loads(bh) if isinstance(bh, str) else bh
            except (json.JSONDecodeError, TypeError):
                schedule['business_hours_parsed'] = {}
        else:
            schedule['business_hours_parsed'] = {}

    # Get voicemail destinations for display
    voicemail_destinations = db.get_voicemail_destinations()

    # Get selected phone number (if any)
    selected_sid = request.args.get('sid')
    selected_number = None
    selected_flow = None
    selected_schedule = None
    selected_queue = None
    selected_voicemail_dest = None

    if selected_sid:
        for number in phone_numbers:
            if number['sid'] == selected_sid:
                selected_number = number
                break

        if selected_number and selected_number.get('call_flow_id'):
            for flow in call_flows:
                if flow['id'] == selected_number['call_flow_id']:
                    selected_flow = flow
                    break

            if selected_flow:
                # Get the schedule
                if selected_flow.get('schedule_id'):
                    for schedule in schedules:
                        if schedule['id'] == selected_flow['schedule_id']:
                            selected_schedule = schedule
                            break

                # Get the queue
                if selected_flow.get('open_queue_id'):
                    for queue in queues:
                        if queue['id'] == selected_flow['open_queue_id']:
                            selected_queue = queue
                            break

                # Get the voicemail destination
                if selected_flow.get('voicemail_destination_id'):
                    for dest in voicemail_destinations:
                        if dest['id'] == selected_flow['voicemail_destination_id']:
                            selected_voicemail_dest = dest
                            break

    return render_template('visualizer.html',
                         phone_numbers=phone_numbers,
                         call_flows=call_flows,
                         schedules=schedules,
                         queues=queues,
                         audio_files=audio_files,
                         voicemail_destinations=voicemail_destinations,
                         selected_sid=selected_sid,
                         selected_number=selected_number,
                         selected_flow=selected_flow,
                         selected_schedule=selected_schedule,
                         selected_queue=selected_queue,
                         selected_voicemail_dest=selected_voicemail_dest,
                         current_user=user)


@web_bp.route('/sync', methods=['POST'])
@admin_required
def sync():
    """Sync phone numbers from Twilio (admin only)."""
    service = get_twilio_service()
    user = get_current_user()
    result = service.sync_phone_numbers(performed_by=_audit_tag(user))

    if result.get("success"):
        flash(f"Synced {result['count']} phone numbers from Twilio", "success")
    else:
        flash(f"Sync failed: {result.get('error')}", "error")

    return redirect(url_for('web.admin_phone_numbers'))


@web_bp.route('/forward/<sid>', methods=['POST'])
@admin_required
def update_forward(sid):
    """Update forwarding for a phone number (admin only)."""
    forward_to = request.form.get('forward_to')

    if not forward_to:
        flash("Forward to number is required", "error")
        return redirect(url_for('web.admin_phone_numbers'))

    service = get_twilio_service()
    user = get_current_user()
    result = service.update_forwarding(sid, forward_to, performed_by=_audit_tag(user))

    if result.get("success"):
        flash(f"Updated forwarding to {result['forward_to']}", "success")
    else:
        flash(f"Failed: {result.get('error')}", "error")

    return redirect(url_for('web.admin_phone_numbers'))


@web_bp.route('/admin/assign/<sid>', methods=['POST'])
@admin_required
def add_assignment(sid):
    """Assign a user to a phone number (admin only)."""
    staff_email = request.form.get('staff_email', '').strip().lower()

    if not staff_email:
        flash("Staff email is required", "error")
        return redirect(url_for('web.admin_phone_numbers'))

    user = get_current_user()
    db = get_db()

    try:
        db.add_assignment(sid, staff_email, True, True, _audit_tag(user))
        db.log_activity(
            action="assign_user",
            target=staff_email,
            details=f"Assigned to phone number {sid}",
            performed_by=_audit_tag(user)
        )
        flash(f"Assigned {staff_email} to phone number", "success")
    except Exception as e:
        if "UNIQUE constraint" in str(e):
            flash(f"{staff_email} is already assigned to this number", "error")
        else:
            flash_error(f"Failed to assign: {e}", e)

    return redirect(url_for('web.admin_phone_numbers'))


@web_bp.route('/admin/unassign/<int:assignment_id>', methods=['POST'])
@admin_required
def remove_assignment(assignment_id):
    """Remove a user assignment (admin only)."""
    user = get_current_user()
    db = get_db()

    db.remove_assignment(assignment_id)
    db.log_activity(
        action="unassign_user",
        target=str(assignment_id),
        details="Removed phone number assignment",
        performed_by=_audit_tag(user)
    )
    flash("Assignment removed", "success")

    return redirect(url_for('web.admin_phone_numbers'))


@web_bp.route('/admin/phone-numbers/<sid>/voicemail-destination', methods=['POST'])
@admin_required
def set_phone_number_voicemail_destination(sid):
    """Set the voicemail destination for a direct-ring phone number."""
    user = get_current_user()
    db = get_db()
    dest_id = request.form.get('voicemail_destination_id', '').strip()
    db.update_phone_number_voicemail_destination(
        sid,
        int(dest_id) if dest_id else None,
        _audit_tag(user)
    )
    flash('Voicemail destination updated.', 'success')
    return redirect(url_for('web.admin_phone_numbers'))


@web_bp.route('/activity')
@login_required
def activity():
    """View activity log."""
    db = get_db()
    activities = db.get_activity_log(limit=100)
    return render_template('activity.html',
                         activities=activities,
                         current_user=get_current_user())


@web_bp.route('/reports')
@login_required
def reports():
    """View call statistics and reporting dashboard.

    Admins see all staff, users with reportees see their team,
    everyone else sees just their own stats.
    """
    from rinq.services.reporting_service import get_reporting_service, resolve_visible_emails

    period = request.args.get('period', 'today')
    user = get_current_user()

    # Scoping is shared with the CSV exports — see resolve_visible_emails()
    team_emails, team_label = resolve_visible_emails(user)

    service = get_reporting_service()
    report_data = service.get_report_data(period, team_emails=team_emails,
                                          include_all_callers=user.is_manager)

    return render_template('reports.html',
                         report=report_data,
                         team_label=team_label,
                         format_duration=service.format_duration,
                         format_wait_time=service.format_wait_time,
                         current_user=get_current_user())


@web_bp.route('/leaderboard')
@login_required
def leaderboard():
    """Call leaderboard — gamified agent performance ranking."""
    from rinq.services.reporting_service import get_reporting_service

    period = request.args.get('period', 'today')
    user = get_current_user()

    # Current staff only — unscoped, former staff stayed on the board forever
    staff_emails = None
    try:
        from rinq.integrations import get_staff_directory
        staff_dir = get_staff_directory()
        if staff_dir:
            staff_emails = [s.get('email') for s in staff_dir.get_active_staff() if s.get('email')] or None
    except Exception as e:
        logger.warning(f"Leaderboard: couldn't load staff list, showing everyone: {e}")

    service = get_reporting_service()
    report_data = service.get_report_data(period, team_emails=staff_emails)

    agents = report_data.get('agent_stats', [])

    by_calls = sorted(agents, key=lambda a: a['answered_calls'], reverse=True)
    by_talk_time = sorted(agents, key=lambda a: a['total_duration_seconds'], reverse=True)

    return render_template('leaderboard.html',
                         period=period,
                         by_calls=by_calls,
                         by_talk_time=by_talk_time,
                         format_duration=service.format_duration,
                         current_user=user,
                         active_nav='leaderboard')


@web_bp.route('/queues')
@manager_required
def queues():
    """Lightweight queue management page for managers — pause controls only."""
    import pytz
    from datetime import datetime as _dt
    from rinq.web.admin_queue_routes import _utc_to_local

    user = get_current_user()
    db = get_db()

    if user.is_admin:
        managed_queues = db.get_queues()
    else:
        managed_queues = db.get_queues_for_manager(user.email)

    now_utc = _dt.now(pytz.utc).isoformat()
    for queue in managed_queues:
        queue['paused_from_local'] = _utc_to_local(queue.get('paused_from'))
        queue['paused_until_local'] = _utc_to_local(queue.get('paused_until'))
        pf, pu = queue.get('paused_from'), queue.get('paused_until')
        if pf:
            if now_utc < pf:
                queue['pause_status'] = 'scheduled'
            elif pu and now_utc > pu:
                queue['pause_status'] = 'expired'
            else:
                queue['pause_status'] = 'active'
        else:
            queue['pause_status'] = None

    return render_template('queues.html', queues=managed_queues, current_user=user)


@web_bp.route('/live')
@manager_required
def live_calls():
    """What's happening on the phones right now (services/live_calls.py)."""
    return render_template('live.html', current_user=get_current_user())


@web_bp.route('/live/data')
@manager_required
def live_calls_data():
    """JSON for /live, polled every few seconds."""
    from rinq.services.live_calls import get_snapshot
    from rinq.tenant.context import get_current_tenant
    tenant = get_current_tenant() or {}
    return jsonify(get_snapshot(get_db(), tenant.get('id', '_none')))


@web_bp.route('/admin/users')
@admin_required
def admin_users():
    """User role management page."""
    from rinq.database.master import get_master_db
    from rinq.tenant.context import get_current_tenant
    user = get_current_user()
    tenant = get_current_tenant()
    master_db = get_master_db()
    users = master_db.get_tenant_users(tenant['id'])
    return render_template('admin_users.html', users=users, current_user=user)


@web_bp.route('/admin/users/set-role', methods=['POST'])
@admin_required
def admin_set_user_role():
    """Change a user's role within this tenant."""
    from rinq.database.master import get_master_db
    from rinq.tenant.context import get_current_tenant
    user = get_current_user()
    tenant = get_current_tenant()
    target_user_id = request.form.get('user_id', '').strip()
    role = request.form.get('role', '').strip()

    if not target_user_id or role not in ('admin', 'manager', 'user'):
        flash('Invalid request.', 'danger')
        return redirect(url_for('web.admin_users'))

    target_user_id = int(target_user_id)
    master_db = get_master_db()

    # Prevent self-demotion
    if str(target_user_id) == str(user.id):
        flash("You can't change your own role.", 'danger')
        return redirect(url_for('web.admin_users'))

    if master_db.set_user_role_in_tenant(target_user_id, tenant['id'], role):
        flash(f'Role updated to {role}.', 'success')
    else:
        flash('User not found in this tenant.', 'danger')

    return redirect(url_for('web.admin_users'))


@web_bp.route('/admin/users/set-recordings-access', methods=['POST'])
@admin_required
def admin_set_recordings_access():
    """Toggle all-recordings access for a user."""
    from rinq.database.master import get_master_db
    from rinq.tenant.context import get_current_tenant
    tenant = get_current_tenant()
    target_user_id = request.form.get('user_id', '').strip()
    value = request.form.get('value') == '1'

    if not target_user_id:
        flash('Invalid request.', 'danger')
        return redirect(url_for('web.admin_users'))

    master_db = get_master_db()
    if master_db.set_user_recordings_access(int(target_user_id), tenant['id'], value):
        flash(f"Recordings access {'granted' if value else 'revoked'}.", 'success')
    else:
        flash('User not found in this tenant.', 'danger')

    return redirect(url_for('web.admin_users'))


@web_bp.route('/recordings')
@login_required
def recordings():
    """View call recordings log with filtering and user settings."""
    db = get_db()
    user = get_current_user()

    # Get filter parameters
    filter_type = request.args.get('type')
    filter_staff = request.args.get('staff')
    filter_phone = request.args.get('phone', '').strip()

    # Get user's recording preference. When the tenant records everything the
    # personal preference no longer decides anything, so the page says so
    # rather than showing a switch that does nothing.
    from rinq.services.recording_service import record_all_enabled, customer_display
    tenant_records_all = record_all_enabled(db)
    recording_enabled = db.get_user_recording_default(user.email)

    # Staff emails this user can see recordings for (None = everyone's)
    from rinq.services.recording_access import visible_staff_emails
    staff_emails = visible_staff_emails(user, mine_only=(filter_staff == 'mine'))

    has_reportees = user.is_manager or (staff_emails and len(staff_emails) > 1)
    recordings_list = db.get_recording_log(
        limit=100,
        call_type=filter_type,
        exclude_voicemail=True,
        staff_emails=staff_emails,
        phone_number=filter_phone or None,
    )
    for rec in recordings_list:
        rec.update(customer_display(rec))

    return render_template('recordings.html',
                         recordings=recordings_list,
                         recording_enabled=recording_enabled,
                         tenant_records_all=tenant_records_all,
                         recordings_group=config.recordings_group_email,
                         filter_type=filter_type,
                         filter_staff=filter_staff,
                         filter_phone=filter_phone,
                         can_filter_staff=has_reportees,
                         current_user=user)


@web_bp.route('/setup')
@admin_required
def setup():
    """Setup page - shows Twilio configuration status and SIP domains.

    Admin-only: exposes Twilio account info and the credential-list inventory.
    """
    service = get_twilio_service()

    sip_domains = []
    credential_lists = []
    account_info = {}
    sip_setup_status = None

    if service.is_configured:
        account_info = service.get_account_info()
        sip_domains = service.get_sip_domains()
        credential_lists = service.get_credential_lists()
        sip_setup_status = service.check_sip_domain_setup()

    return render_template('setup.html',
                         configured=service.is_configured,
                         account_info=account_info,
                         sip_domains=sip_domains,
                         credential_lists=credential_lists,
                         sip_setup_status=sip_setup_status,
                         current_user=get_current_user())


@web_bp.route('/setup/link-credential-list', methods=['POST'])
@admin_required
def link_credential_list():
    """Link the configured credential list to the SIP domain."""
    service = get_twilio_service()

    if not get_twilio_config('twilio_sip_credential_list_sid'):
        flash('No credential list configured in .env', 'error')
        return redirect(url_for('web.setup'))

    domains = service.get_sip_domains()
    if not domains:
        flash('No SIP domain found. Create one in Twilio Console first.', 'error')
        return redirect(url_for('web.setup'))

    domain_sid = domains[0]['sid']
    result = service.associate_credential_list_with_domain(domain_sid, get_twilio_config('twilio_sip_credential_list_sid'))

    if result.get('success'):
        calls_status = result.get('calls', 'unknown')
        reg_status = result.get('registrations', 'unknown')

        if calls_status == 'already_linked' and reg_status == 'already_linked':
            flash('Credential list was already linked for both calls and registrations', 'info')
        else:
            msgs = []
            if reg_status == 'linked':
                msgs.append('registrations')
            if calls_status == 'linked':
                msgs.append('calls')
            if msgs:
                flash(f'Credential list linked for {" and ".join(msgs)}!', 'success')
            else:
                flash('Credential list linking complete', 'success')
    else:
        flash(f'Failed to link: calls={result.get("calls")}, registrations={result.get("registrations")}', 'error')

    return redirect(url_for('web.setup'))


# =============================================================================
# Desk Phone Management
# =============================================================================

@web_bp.route('/desk-phones')
@admin_required
def desk_phones():
    """Desk phone credential management page."""
    service = get_twilio_service()
    db = get_db()

    configured = bool(get_twilio_config('twilio_sip_credential_list_sid'))

    # Get SIP domain for display
    sip_domain = None
    if service.is_configured:
        domains = service.get_sip_domains()
        if domains:
            sip_domain = domains[0]['domain_name']

    # Each credential is annotated with whether a handset actually answers when
    # we ring it. Twilio can't tell us who is registered, so this is derived
    # from ring outcomes — a credential set to ring with no responding handset
    # is a desk phone that was never set up, or is logged in as someone else.
    users = db.get_desk_phone_health() if configured else []
    # Shared desk phones are listed in their own section — ring health is a
    # per-person signal and means nothing for a handset.
    users = [u for u in users if not u.get('is_shared_device')]
    shared_phones = db.get_shared_desk_phones() if configured else []
    from rinq.tenant.context import get_current_tenant
    tenant_id = (get_current_tenant() or {}).get('id')
    for p in shared_phones:
        p['screen_url'] = _phone_screen_url(tenant_id, p['username']) if tenant_id else None

    # Only alert on a phone that demonstrably worked and then stopped. Users
    # who never had one responding are almost always browser-only — ring_sip
    # defaults on, so flagging those would bury the real faults.
    needs_attention = [u for u in users
                       if u['expects_desk_phone'] and u['sip_status']['regressed']]

    from rinq.services import sip_auth_alerts

    staff_choices = _desk_phone_staff_choices(db) if configured else []
    return render_template('desk_phones.html',
                         configured=configured,
                         sip_domain=sip_domain,
                         users=users,
                         shared_phones=shared_phones,
                         staff_choices=staff_choices,
                         login_choices=[s for s in staff_choices
                                        if s['email'] not in {(u.get('staff_email') or '').lower() for u in users}],
                         number_choices=_desk_phone_number_choices(db) if configured else [],
                         company_default=get_twilio_config('twilio_default_caller_id'),
                         needs_attention=needs_attention,
                         sign_ins=sip_auth_alerts.failing_phones(db),
                         known_addresses=sip_auth_alerts.get_known_addresses(db),
                         current_user=get_current_user())


def _desk_phone_staff_choices(db) -> list[dict]:
    """Everyone who hasn't left, for the "who's on this phone" picker, by name.

    Not just Tina-active staff: someone who has never used the phones is
    exactly who gets put on a shared desk phone for the first time.
    """
    names = {u['staff_email']: u.get('friendly_name')
             for u in db.get_users() if u.get('staff_email')}
    choices = [{
        'email': e['email'],
        'extension': e.get('extension'),
        'name': names.get(e['email']) or e['email'].split('@')[0],
    } for e in db.get_all_staff_extensions()
        if e.get('is_active') or not e.get('is_active_locked')]
    return sorted(choices, key=lambda c: c['name'].lower())


def _desk_phone_number_choices(db) -> list[dict]:
    """Numbers a shared phone may show when nobody is logged in to it.

    Owned numbers plus active verified caller IDs, named by the office name
    where there is one (a friendly_name that is just the number's own digits
    is no name — gotcha 39).
    """
    def _name(row, digits):
        name = ((row or {}).get('friendly_name') or '').strip()
        return None if not name or ''.join(c for c in name if c.isdigit()) == digits else name

    rows = {}
    for vc in db.get_verified_caller_ids(active_only=True):
        rows[vc['phone_number']] = vc
    for pn in db.get_phone_numbers():
        rows.setdefault(pn['phone_number'], pn)
    choices = []
    for number, row in rows.items():
        digits = ''.join(c for c in number if c.isdigit())
        choices.append({'number': number, 'name': _name(row, digits)})
    return sorted(choices, key=lambda c: ((c['name'] or '~').lower(), c['number']))


def _shared_phone_username(name: str) -> str:
    """'Hume desk 3' -> 'desk_hume_desk_3'.

    The desk_ prefix keeps it clear of the usernames derived from staff
    emails, which credential sync auto-links to people by name.
    """
    slug = ''.join(c if c.isalnum() else '_' for c in name.lower())
    slug = '_'.join(part for part in slug.split('_') if part)
    return f"desk_{slug}"


def _phone_screen_token(tenant_id: str, username: str) -> str:
    """Unguessable key for a shared phone's screen page.

    The handset fetches the page with no login, so the URL itself is the
    credential. It only reveals who is sitting at that phone.
    """
    import hashlib
    import hmac
    from flask import current_app
    msg = f"phone-screen:{tenant_id}:{username}".encode()
    return hmac.new(current_app.secret_key.encode(), msg, hashlib.sha256).hexdigest()[:20]


def _phone_screen_url(tenant_id: str, username: str) -> str:
    base = request.url_root.rstrip('/').replace('http://', 'https://')
    return f"{base}/phone-screen/{tenant_id}/{username}/{_phone_screen_token(tenant_id, username)}"


def _phone_screen_occupant(tenant_id, username, token):
    """Check a phone-screen URL and return (name, extension) of who is on the
    phone, or (None, None). 404s on a bad token or a non-shared login.

    These URLs are fetched by handsets with no session — so tenant resolution
    skips this path (middleware) and the tenant is set here, only after the
    token checks out.
    """
    import hmac
    from flask import abort, g
    from rinq.database.master import get_master_db

    if not hmac.compare_digest(token, _phone_screen_token(tenant_id, username)):
        abort(404)
    tenant = get_master_db().get_tenant(tenant_id)
    if not tenant:
        abort(404)
    g.tenant = tenant
    db = get_db()

    phone = db.get_user_by_username(username)
    if not phone or not phone.get('is_shared_device'):
        abort(404)

    email = db.get_staff_email_for_sip_username(username)
    if not email:
        return None, None
    person = db.get_user_by_email(email)
    name = (person or {}).get('friendly_name') or email.split('@')[0]
    return name, (db.get_staff_extension(email) or {}).get('extension')


@web_bp.route('/phone-screen/<tenant_id>/<username>/<token>/prov/<path:filename>')
def phone_screen_provisioning(tenant_id, username, token, filename):
    """Yealink auto-provisioning: set only the line label to who is on it.

    The handset is pointed (Settings -> Auto Provision, repeatedly) at
    .../prov/ and asks for <its MAC>.cfg plus a model-wide common file. Only
    the MAC file is answered, and it carries one setting — the label beside
    the line key. Nothing that could take the phone off Tina.
    """
    from flask import abort
    if not filename.lower().endswith('.cfg') or filename.lower().startswith('y0000'):
        abort(404)  # common/model files: nothing to say
    name, ext = _phone_screen_occupant(tenant_id, username, token)
    if name:
        # A T41S line key fits ~7 characters: first name only (*50 alone
        # says who is on the phone, extension and all).
        label = name.split()[0]
    else:
        label = "Nobody"
    label = ''.join(c for c in label if c.isprintable() and c not in '\r\n')
    resp = make_response(f"#!version:1.0.0.1\naccount.1.label = {label}\n")
    resp.headers['Content-Type'] = 'text/plain; charset=utf-8'
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@web_bp.route('/phone-screen/<tenant_id>/<username>/<token>')
def phone_screen(tenant_id, username, token):
    """What a shared desk phone shows on its idle screen: who is on it.

    Fetched by the handset's own browser (Polycom idle browser / screen
    saver) on a timer.
    """
    from markupsafe import escape

    name, ext = _phone_screen_occupant(tenant_id, username, token)
    if name:
        lines = [f"<b>{escape(name)}</b>"]
        if ext:
            lines.append(f"Ext {escape(ext)}")
        lines.append("*51 to log out")
    else:
        lines = ["<b>Nobody logged in</b>", "Dial *50 + your ext"]

    body = "<br/>".join(lines)
    html = (f'<html><head><title>Tina</title></head><body>{body}</body></html>')
    resp = make_response(html)
    resp.headers['Content-Type'] = 'text/html; charset=utf-8'
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@web_bp.route('/desk-phones/shared', methods=['POST'])
@admin_required
def add_shared_desk_phone():
    """Create a shared desk phone login (JSON in and out, no reload)."""
    db = get_db()
    user = get_current_user()
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    if not name:
        return jsonify({'success': False, 'error': 'Give the phone a name, e.g. Hume desk 3'}), 400

    cred_list_sid = get_twilio_config('twilio_sip_credential_list_sid')
    if not cred_list_sid:
        return jsonify({'success': False, 'error': 'Desk phone credentials not configured'}), 400

    username = _shared_phone_username(name)
    if username == 'desk_' or db.get_user_by_username(username):
        return jsonify({'success': False, 'error': f'A phone login called {username} already exists'}), 400

    password = _generate_sip_password()
    result = get_twilio_service().create_user_credential(
        credential_list_sid=cred_list_sid,
        username=username,
        password=password,
        friendly_name=name,
    )
    if not result.get('success'):
        return jsonify({'success': False, 'error': result.get('error')}), 400

    db.mark_shared_desk_phone(result['sid'])
    db.log_activity(
        action="create_shared_desk_phone",
        target=username,
        details=f"Created shared desk phone {name}",
        performed_by=_audit_tag(user),
    )
    return jsonify({'success': True, 'sid': result['sid'], 'username': username,
                    'password': password, 'name': name})


@web_bp.route('/desk-phones/shared/<sid>/caller-id', methods=['POST'])
@admin_required
def set_shared_desk_phone_caller_id(sid):
    """The number a shared phone shows when nobody is logged in (save in place)."""
    db = get_db()
    user = get_current_user()
    phone = db.get_user(sid)
    if not phone or not phone.get('is_shared_device'):
        return jsonify({'success': False, 'error': 'Not a shared desk phone'}), 404

    number = ((request.get_json(silent=True) or {}).get('number') or '').strip() or None
    if number and number not in {c['number'] for c in _desk_phone_number_choices(db)}:
        return jsonify({'success': False, 'error': 'Not one of our numbers'}), 400

    db.update_user_default_caller_id(sid, number, updated_by=_audit_tag(user))
    db.log_activity(
        action="shared_desk_phone_caller_id",
        target=phone['username'],
        details=f"Number when nobody is logged in: {number or 'company default'}",
        performed_by=_audit_tag(user),
    )
    return jsonify({'success': True})


@web_bp.route('/desk-phones/shared/<sid>/notes', methods=['POST'])
@admin_required
def set_shared_desk_phone_notes(sid):
    """Free-text note on a shared phone (save in place on blur)."""
    db = get_db()
    user = get_current_user()
    phone = db.get_user(sid)
    if not phone or not phone.get('is_shared_device'):
        return jsonify({'success': False, 'error': 'Not a shared desk phone'}), 404

    notes = ((request.get_json(silent=True) or {}).get('notes') or '').strip()[:1000] or None
    db.update_user_notes(sid, notes, updated_by=_audit_tag(user))
    db.log_activity(
        action="shared_desk_phone_notes",
        target=phone['username'],
        details=f"Notes: {notes or '(cleared)'}",
        performed_by=_audit_tag(user),
    )
    return jsonify({'success': True})


@web_bp.route('/desk-phones/shared/<sid>/occupant', methods=['POST'])
@admin_required
def set_shared_desk_phone_occupant(sid):
    """Put someone on a shared desk phone, or empty it (JSON, save in place)."""
    db = get_db()
    user = get_current_user()
    phone = db.get_user(sid)
    if not phone or not phone.get('is_shared_device'):
        return jsonify({'success': False, 'error': 'Not a shared desk phone'}), 404

    email = ((request.get_json(silent=True) or {}).get('email') or '').strip().lower()
    if not email:
        previous = db.log_out_desk_phone(phone['username'])
        if previous:
            db.log_activity(
                action="desk_phone_logout",
                target=phone['username'],
                details=f"{previous} logged out by admin",
                performed_by=_audit_tag(user),
            )
        return jsonify({'success': True, 'note': None})

    if not db.get_staff_extension(email):
        return jsonify({'success': False, 'error': 'That person has no extension'}), 400

    moved = db.log_in_desk_phone(phone['username'], email, performed_by=_audit_tag(user))
    details = f"{email} logged in by admin"
    note = None
    if moved['previous_phone']:
        details += f", moved off {moved['previous_phone']}"
        other = db.get_user_by_username(moved['previous_phone'])
        note = f"Moved off {(other or {}).get('friendly_name') or moved['previous_phone']}"
    if moved['previous_occupant']:
        details += f", replacing {moved['previous_occupant']}"
    db.log_activity(
        action="desk_phone_login",
        target=phone['username'],
        details=details,
        performed_by=_audit_tag(user),
    )
    return jsonify({'success': True, 'note': note, 'moved_from_username': moved['previous_phone']})


@web_bp.route('/desk-phones/known-addresses', methods=['POST'])
@admin_required
def save_sip_known_addresses():
    """Save the store address list (save-in-place, JSON in and out)."""
    from rinq.services import sip_auth_alerts

    data = request.get_json(silent=True) or {}
    user = get_current_user()
    saved = sip_auth_alerts.save_known_addresses(
        get_db(), data.get('addresses') or [], f'session:{user.email}')
    return jsonify({'success': True, 'addresses': saved})


@web_bp.route('/desk-phones/add', methods=['POST'])
@admin_required
def add_desk_phone():
    """Add a new desk phone credential."""
    service = get_twilio_service()
    user = get_current_user()

    username = request.form.get('username', '').strip()
    password = request.form.get('password', '')
    friendly_name = request.form.get('friendly_name', '').strip() or username

    if not username or not password:
        flash('Username and password are required', 'error')
        return redirect(url_for('web.desk_phones'))

    if len(password) < 12:
        flash('Password must be at least 12 characters', 'error')
        return redirect(url_for('web.desk_phones'))

    if not get_twilio_config('twilio_sip_credential_list_sid'):
        flash('Credential list not configured', 'error')
        return redirect(url_for('web.desk_phones'))

    result = service.create_user_credential(
        credential_list_sid=get_twilio_config('twilio_sip_credential_list_sid'),
        username=username,
        password=password,
        friendly_name=friendly_name
    )

    if result.get('success'):
        flash(f'Created desk phone user: {username}', 'success')
        db = get_db()
        db.log_activity(
            action="create_desk_phone",
            target=username,
            details=f"Created SIP credential for {friendly_name}",
            performed_by=_audit_tag(user)
        )
    else:
        flash(f'Failed to create user: {result.get("error")}', 'error')

    return redirect(url_for('web.desk_phones'))


@web_bp.route('/desk-phones/personal', methods=['POST'])
@admin_required
def add_personal_login():
    """Give one person their own SIP login (e.g. Zoiper on a mobile).

    Staff no longer get one automatically — desk phones are shared handsets.
    """
    db = get_db()
    email = request.form.get('email', '').strip().lower()
    person = next((s for s in _desk_phone_staff_choices(db) if s['email'] == email), None)
    if not person:
        flash('Pick a staff member', 'error')
        return redirect(url_for('web.desk_phones'))

    credential, error = _ensure_personal_sip_credential(email, person['name'], get_current_user())
    if error:
        flash(f'Could not create a login for {person["name"]}: {error}', 'error')
    else:
        flash(f'{person["name"]} has a phone login: {credential["username"]}. '
              f'Use Show Password below for the password.', 'success')
    return redirect(url_for('web.desk_phones'))


@web_bp.route('/desk-phones/delete/<sid>', methods=['POST'])
@admin_required
def delete_desk_phone(sid):
    """Delete a desk phone credential."""
    service = get_twilio_service()
    db = get_db()
    user = get_current_user()

    # Get user info before deleting
    desk_user = db.get_user(sid)
    if not desk_user:
        flash('User not found', 'error')
        return redirect(url_for('web.desk_phones'))

    if not get_twilio_config('twilio_sip_credential_list_sid'):
        flash('Credential list not configured', 'error')
        return redirect(url_for('web.desk_phones'))

    # Delete from Twilio
    result = service.delete_user_credential(
        credential_list_sid=get_twilio_config('twilio_sip_credential_list_sid'),
        credential_sid=sid
    )

    if result.get('success'):
        # Delete from local DB
        db.log_out_desk_phone(desk_user['username'])
        db.delete_user(sid)
        flash(f'Deleted desk phone user: {desk_user["username"]}', 'success')
        db.log_activity(
            action="delete_desk_phone",
            target=desk_user["username"],
            details=f"Deleted SIP credential",
            performed_by=_audit_tag(user)
        )
    else:
        flash(f'Failed to delete user: {result.get("error")}', 'error')

    return redirect(url_for('web.desk_phones'))


@web_bp.route('/desk-phones/sync', methods=['POST'])
@admin_required
def sync_desk_phones():
    """Sync desk phone credentials from Twilio."""
    service = get_twilio_service()
    user = get_current_user()

    result = service.sync_credentials(performed_by=_audit_tag(user))

    if result.get('success'):
        flash(f'Synced {result["count"]} credentials ({result["added"]} added, {result["updated"]} updated)', 'success')
    else:
        flash(f'Sync failed: {result.get("error")}', 'error')

    return redirect(url_for('web.desk_phones'))


@web_bp.route('/desk-phones/<sid>/password', methods=['GET'])
@admin_required
def get_desk_phone_password(sid):
    """Get the stored password for a desk phone credential (admin only)."""
    db = get_db()
    password = db.get_user_password(sid)

    if password:
        return jsonify({"success": True, "password": password})
    else:
        return jsonify({
            "success": False,
            "error": "No password stored. Password was created before this feature, or user needs to regenerate."
        }), 404


@web_bp.route('/desk-phones/<sid>/regenerate', methods=['POST'])
@admin_required
def admin_regenerate_password(sid):
    """Regenerate a desk phone password (admin only)."""
    service = get_twilio_service()
    db = get_db()
    user = get_current_user()

    if not get_twilio_config('twilio_sip_credential_list_sid'):
        flash('Desk phone credentials not configured', 'error')
        return redirect(url_for('web.desk_phones'))

    # Get the credential
    credential = db.get_user(sid)
    if not credential:
        flash('Credential not found', 'error')
        return redirect(url_for('web.desk_phones'))

    # Generate new password
    new_password = _generate_sip_password()

    # Update in Twilio
    result = service.update_user_credential_password(
        credential_list_sid=get_twilio_config('twilio_sip_credential_list_sid'),
        credential_sid=sid,
        new_password=new_password
    )

    if result.get('success'):
        db.log_activity(
            action="admin_regenerate_password",
            target=credential['username'],
            details=f"Admin regenerated SIP password for {credential.get('friendly_name', credential['username'])}",
            performed_by=_audit_tag(user)
        )
        flash(f"Password regenerated for {credential.get('friendly_name', credential['username'])}", 'success')
    else:
        flash(f'Failed to regenerate password: {result.get("error")}', 'error')

    return redirect(url_for('web.desk_phones'))


# =============================================================================
# User Desk Phone (Self-Service)
# =============================================================================

_SIP_WORDS = [
    'alpha', 'beach', 'brave', 'cedar', 'chase', 'cloud', 'coral', 'crane',
    'delta', 'drift', 'eagle', 'ember', 'fable', 'flame', 'frost', 'grace',
    'grove', 'haven', 'ivory', 'jewel', 'knack', 'lemon', 'light', 'lunar',
    'maple', 'melon', 'noble', 'ocean', 'olive', 'pearl', 'piano', 'plaza',
    'pulse', 'quail', 'rapid', 'raven', 'ridge', 'river', 'robin', 'royal',
    'sage', 'solar', 'spark', 'stone', 'storm', 'sugar', 'swift', 'tango',
    'thorn', 'tiger', 'trail', 'trend', 'tulip', 'ultra', 'valor', 'velvet',
    'vivid', 'waltz', 'wheat', 'world', 'zephyr',
]


def _generate_sip_password() -> str:
    """Generate a memorable passphrase for SIP credentials.

    Produces passwords like: Coral-Storm-Maple-47
    Meets Twilio requirements: 12+ chars, uppercase, lowercase, digit.
    """
    import secrets
    words = [secrets.choice(_SIP_WORDS).capitalize() for _ in range(3)]
    number = secrets.randbelow(90) + 10  # 10-99
    return f"{words[0]}-{words[1]}-{words[2]}-{number}"


def _email_to_sip_username(email: str) -> str:
    """Convert email to a valid SIP username.

    SIP usernames should be simple alphanumeric with limited special chars.
    We use the part before @ and replace dots with underscores.
    """
    local_part = email.split('@')[0]
    # Replace dots and other chars with underscores, lowercase
    username = local_part.lower().replace('.', '_').replace('+', '_')
    # Remove any other non-alphanumeric chars except underscore
    username = ''.join(c for c in username if c.isalnum() or c == '_')
    return username


@web_bp.route('/my-desk-phone')
@login_required
def my_desk_phone():
    """Redirect old desk phone page to combined devices page."""
    return _settings_redirect()


@web_bp.route('/my-desk-phone/caller-id', methods=['POST'])
@login_required
def set_desk_phone_caller_id():
    """Set the user's active caller ID and toggle target for outbound calls."""
    caller_id = request.form.get('caller_id', '').strip()
    alternate_caller_id = request.form.get('alternate_caller_id', '').strip()

    user = get_current_user()
    db = get_db()

    ext = db.get_staff_extension(user.email)
    if not ext:
        flash('No staff extension found', 'error')
        return _settings_redirect()

    db.update_staff_extension_caller_id(
        email=user.email,
        caller_id=caller_id if caller_id else None,
        updated_by=_audit_tag(user)
    )
    db.update_staff_extension_alternate_caller_id(
        email=user.email,
        caller_id=alternate_caller_id if alternate_caller_id else None,
        updated_by=_audit_tag(user)
    )

    db.log_activity(
        action="set_default_caller_id",
        target=user.email,
        details=f"Active: {caller_id or 'None'}, Toggle target: {alternate_caller_id or 'None'}",
        performed_by=_audit_tag(user)
    )

    flash('Caller ID settings updated', 'success')
    return _settings_redirect()


@web_bp.route('/my-desk-phone/swap-caller-id', methods=['POST'])
@login_required
def swap_desk_phone_caller_id():
    """Swap the user's active caller ID with their toggle target.

    Used by the softphone swap button. Returns JSON with the new state.
    """
    user = get_current_user()
    db = get_db()

    result = db.swap_staff_extension_caller_id(
        email=user.email,
        updated_by=_audit_tag(user)
    )
    if not result:
        return jsonify({
            'ok': False,
            'error': 'No toggle target configured. Set one in Settings on the My Numbers page.'
        }), 400

    db.log_activity(
        action="swap_caller_id",
        target=user.email,
        details=f"Swapped to active={result['default_caller_id']}, target={result['alternate_caller_id']}",
        performed_by=_audit_tag(user)
    )
    from rinq.services.caller_id import caller_id_label
    return jsonify({
        'ok': True,
        'active_caller_id': result['default_caller_id'],
        'toggle_target': result['alternate_caller_id'],
        'active_display': caller_id_label(result['default_caller_id'], db),
        'toggle_display': caller_id_label(result['alternate_caller_id'], db),
    })


def _ensure_personal_sip_credential(email: str, name: str, actor) -> tuple:
    """Find or create a person's own SIP login (desk phone / Zoiper).

    Returns (credential, error). Links an existing Twilio credential with the
    same username rather than failing on the duplicate.
    """
    service = get_twilio_service()
    db = get_db()
    cred_list_sid = get_twilio_config('twilio_sip_credential_list_sid')
    if not cred_list_sid:
        return None, 'Desk phone credentials not configured'

    credential = db.get_user_by_email(email)
    if credential:
        return credential, None

    username = _email_to_sip_username(email)
    existing_creds = service.get_credentials_in_list(cred_list_sid)
    existing_cred = next((c for c in existing_creds if c['username'] == username), None)

    if existing_cred:
        db.upsert_user({
            "sid": existing_cred['sid'],
            "username": username,
            "friendly_name": name,
            "staff_email": email,
            "is_active": 1,
            "synced_at": None,
        })
        db.log_activity(
            action="link_desk_phone",
            target=username,
            details=f"Linked existing SIP credential to {name}",
            performed_by=_audit_tag(actor)
        )
        return db.get_user_by_email(email), None

    result = service.create_user_credential(
        credential_list_sid=cred_list_sid,
        username=username,
        password=_generate_sip_password(),
        friendly_name=name,
        staff_email=email
    )
    if not result.get('success'):
        return None, result.get('error') or 'Twilio refused the new login'

    db.log_activity(
        action="create_desk_phone",
        target=username,
        details=f"Created personal SIP login for {name}",
        performed_by=_audit_tag(actor)
    )
    return db.get_user_by_email(email), None


@web_bp.route('/my-devices')
@login_required
def my_devices():
    """Old My Devices / My settings page — it's all in the home page's Settings card now."""
    return _settings_redirect()


def _tenant_sip_domain():
    """The tenant's SIP domain, from its record or (fallback) Twilio."""
    sip_domain = get_twilio_config('twilio_sip_domain')
    service = get_twilio_service()
    if not sip_domain and service.is_configured:
        domains = service.get_sip_domains()
        if domains:
            sip_domain = domains[0]['domain_name']
    return sip_domain


@web_bp.route('/my-devices/vvx300-setup')
@login_required
def vvx300_setup_old():
    """The guide moved to the admin Desk phones area."""
    return redirect(url_for('web.vvx300_setup'))


@web_bp.route('/desk-phones/vvx300-setup')
@admin_required
def vvx300_setup():
    """Setup guide for Polycom VVX 300 desk phones."""
    return render_template('vvx300_setup.html',
                         sip_domain=_tenant_sip_domain(),
                         current_user=get_current_user())


@web_bp.route('/my-devices/ring-settings', methods=['POST'])
@login_required
def update_ring_settings():
    """Update user's ring settings (which devices ring on incoming calls)."""
    db = get_db()
    user = get_current_user()

    # Checkboxes only submit if checked, so missing = False
    ring_browser = 'ring_browser' in request.form
    ring_sip = 'ring_sip' in request.form

    db.update_user_ring_settings(
        email=user.email,
        ring_browser=ring_browser,
        ring_sip=ring_sip,
        updated_by=_audit_tag(user)
    )

    db.log_activity(
        action="update_ring_settings",
        target=user.email,
        details=f"Ring browser: {ring_browser}, Ring SIP: {ring_sip}",
        performed_by=_audit_tag(user)
    )

    flash('Ring settings updated.', 'success')
    return _settings_redirect()


@web_bp.route('/phone')
@login_required
def phone():
    """Browser-based softphone for making and receiving calls."""
    service = get_twilio_service()
    user = get_current_user()

    if not service.is_configured:
        return render_template('setup_required.html',
                             current_user=user)

    db = get_db()

    # Resolve outbound caller ID via priority chain
    from rinq.services.caller_id import resolve_caller_id, caller_id_label
    cid = resolve_caller_id(user.email, db)
    default_caller_id = cid['caller_id']
    caller_id_display = cid['display']

    # Check if API key is configured (required for browser phone)
    api_key_configured = bool(get_twilio_config('twilio_api_key') and get_twilio_config('twilio_api_secret'))
    twiml_app_configured = bool(get_twilio_config('twilio_twiml_app_sid'))

    # Get staff extension and dial-in number for display
    staff_ext = db.get_or_create_staff_extension(user.email, f'session:{user.email}')
    ext_directory_number = db.get_bot_setting('extension_directory_number')

    # Toggle target for the swap button (label only — the swap endpoint
    # re-resolves the active number itself).
    alternate_caller_id = staff_ext.get('alternate_caller_id') if staff_ext else None
    alternate_caller_id_display = caller_id_label(alternate_caller_id, db) \
        if alternate_caller_id else None

    response = make_response(render_template('phone.html',
                         default_caller_id=default_caller_id,
                         caller_id_display=caller_id_display,
                         alternate_caller_id=alternate_caller_id,
                         alternate_caller_id_display=alternate_caller_id_display,
                         api_key_configured=api_key_configured,
                         twiml_app_configured=twiml_app_configured,
                         staff_ext=staff_ext,
                         ext_directory_number=ext_directory_number,
                         current_user=user))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


# =============================================================================
# Extracted route modules
# =============================================================================
from rinq.web.admin_queue_routes import register as _register_queue_routes
_register_queue_routes(web_bp)

from rinq.web.admin_flow_routes import register as _register_flow_routes
_register_flow_routes(web_bp)

from rinq.web.admin_schedule_routes import register as _register_schedule_routes
_register_schedule_routes(web_bp)

from rinq.web.admin_audio_routes import register as _register_audio_routes
_register_audio_routes(web_bp)

from rinq.web.admin_storage_routes import register as _register_storage_routes
_register_storage_routes(web_bp)

from rinq.web.personal_voicemail_routes import register as _register_personal_vm_routes
_register_personal_vm_routes(web_bp)
