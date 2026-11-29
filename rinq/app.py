"""
Rinq — Cloud Phone System
"""

import sys
import os
import json
import logging
from pathlib import Path

# Add parent directory to path
ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from flask import Flask, jsonify, redirect, session
from werkzeug.middleware.proxy_fix import ProxyFix

from rinq.config import config
from rinq.integrations import init_integrations

# Configure logging
_LOG_LEVELS = {
    'CRITICAL': logging.CRITICAL,
    'ERROR': logging.ERROR,
    'WARNING': logging.WARNING,
    'WARN': logging.WARNING,
    'INFO': logging.INFO,
    'DEBUG': logging.DEBUG,
}


def _log_level(env_var, default):
    """Resolve a log level from an env var, falling back to `default`."""
    return _LOG_LEVELS.get(os.environ.get(env_var, '').strip().upper(), default)


logging.basicConfig(
    level=_log_level('RINQ_LOG_LEVEL', logging.INFO),
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)

# basicConfig sets the level on the ROOT logger, so every third-party library
# inherits it. The Twilio SDK's http client logs the request line plus every
# request and response header at INFO — ~13 syslog lines per API call, which
# measured ~29 MB/day of syslog on production. Cap the chatty ones at WARNING so
# their errors still surface. Set RINQ_HTTP_LOG_LEVEL=INFO (or DEBUG) to turn
# the raw HTTP traffic back on when debugging Twilio API calls.
_HTTP_LOG_LEVEL = _log_level('RINQ_HTTP_LOG_LEVEL', logging.WARNING)
for _noisy_logger in ('twilio.http_client', 'urllib3', 'urllib3.connectionpool'):
    logging.getLogger(_noisy_logger).setLevel(_HTTP_LOG_LEVEL)

logger = logging.getLogger(__name__)

# Twilio picks how to play a <Play> file from its Content-Type, and the
# server's mime table has no .wav, so silence-1s.wav (Stuart's recording hop)
# went out as application/octet-stream. Say it outright.
import mimetypes
mimetypes.add_type('audio/wav', '.wav')

# Create Flask app
app = Flask(__name__)
_secret_key = os.environ.get('FLASK_SECRET_KEY')
if not _secret_key and not os.getenv('FLASK_DEBUG', '').lower() == 'true':
    raise RuntimeError("FLASK_SECRET_KEY must be set in production. Generate one with: python -c \"import secrets; print(secrets.token_hex(32))\"")
app.secret_key = _secret_key or 'dev-secret-key-change-in-prod'
app.config['BOT_NAME'] = config.name

# Add custom Jinja2 filters
@app.template_filter('local_time')
def local_time_filter(value, fmt='%-d %b %H:%M'):
    """Show a stored (UTC) datetime in Sydney time. Naive values are UTC."""
    if not value:
        return ''
    import pytz
    from datetime import timezone as _tz
    if value.tzinfo is None:
        value = value.replace(tzinfo=_tz.utc)
    return value.astimezone(pytz.timezone('Australia/Sydney')).strftime(fmt)


@app.template_filter('fromjson')
def fromjson_filter(value):
    """Parse JSON string into Python object."""
    if not value:
        return {}
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError) as e:
        # Stored values are written with json.dumps, so a parse failure here
        # means corrupt data worth knowing about.
        logger.warning(f"fromjson filter could not parse value {str(value)[:80]!r}: {e}")
        return {}

# ProxyFix for production (nginx)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

# Initialize auth — standalone (default) or GatewayAuth (bot-team)
auth_mode = os.environ.get('RINQ_AUTH', 'standalone')
import rinq.services.auth as auth_module

if auth_mode == 'standalone':
    from rinq.auth.oauth import auth_bp as standalone_auth_bp
    from rinq.auth.decorators import (
        login_required, admin_required, manager_required, get_current_user,
    )
    app.register_blueprint(standalone_auth_bp)
    auth_module.login_required = login_required
    auth_module.admin_required = admin_required
    auth_module.manager_required = manager_required
    auth_module.get_current_user = get_current_user
    logger.info("Auth mode: standalone (direct Google OAuth)")
else:
    from shared.auth import GatewayAuth
    auth = GatewayAuth(app, config)
    auth_module.auth = auth
    auth_module.login_required = auth.login_required
    auth_module.admin_required = auth.admin_required
    auth_module.manager_required = getattr(auth, 'manager_required', auth.admin_required)
    auth_module.get_current_user = auth.get_current_user
    logger.info("Auth mode: gateway (Chester/GatewayAuth)")

# Initialize integrations (none by default, watson for bot-team)
integration_provider = os.environ.get('RINQ_INTEGRATIONS', 'none')
init_integrations(integration_provider)

# Multi-tenant middleware
from rinq.tenant.middleware import resolve_tenant
app.before_request(resolve_tenant)

# Context processor for shared CSS and staging banner
@app.context_processor
def inject_globals():
    ctx = {}
    try:
        from shared.config.ports import get_shared_css_context, get_staging_banner_context
        ctx = get_shared_css_context()
        ctx.update(get_staging_banner_context())
    except ImportError:
        # Standalone mode — no shared CSS from Chester. Expected, no log needed.
        ctx['shared_css_url'] = None
        ctx['staging_banner'] = False
    except Exception:
        logger.exception("Failed to load shared CSS/staging banner context")
        ctx['shared_css_url'] = None
        ctx['staging_banner'] = False
    ctx['config'] = config
    # Per-tenant branding overrides default product name
    from flask import g
    tenant = getattr(g, 'tenant', None)
    if tenant and tenant.get('product_name'):
        ctx['product_name'] = tenant['product_name']
    else:
        ctx['product_name'] = config.product_name
    # Build identity the page was served with — the client compares this
    # against /api/version to detect it's running a stale build (notably a
    # long-open PWA window that never reloaded). See issue #7.
    ctx['app_version'] = config.git_hash or ''
    return ctx

# Import blueprints AFTER auth is initialized
from rinq.api.routes import api_bp
from rinq.web.routes import web_bp

# Register blueprints
app.register_blueprint(api_bp, url_prefix='/api')
app.register_blueprint(web_bp)

# Register error handlers
try:
    from shared.error_handlers import register_error_handlers
    register_error_handlers(app, logger, superadmin_emails='auto')
except ImportError:
    # Standalone mode — error handlers
    from flask import render_template, request as flask_request

    def _wants_json():
        return (flask_request.path.startswith('/api/') or
                flask_request.accept_mimetypes.best == 'application/json')

    def _error_ctx():
        from flask import g
        tenant = getattr(g, 'tenant', None)
        return tenant.get('product_name') if tenant and tenant.get('product_name') else config.product_name

    @app.errorhandler(404)
    def not_found(e):
        if _wants_json():
            return jsonify({'error': 'Not found'}), 404
        return render_template('error.html', code=404,
                               title='Page not found',
                               message="The page you're looking for doesn't exist or has been moved.",
                               product_name=_error_ctx()), 404

    @app.errorhandler(500)
    def server_error(e):
        logger.exception("Server error")
        if _wants_json():
            return jsonify({'error': 'Internal server error'}), 500
        return render_template('error.html', code=500,
                               title='Something went wrong',
                               message="We hit an unexpected error. Try refreshing the page.",
                               product_name=_error_ctx()), 500

    @app.errorhandler(403)
    def forbidden(e):
        if _wants_json():
            return jsonify({'error': 'Forbidden'}), 403
        return render_template('error.html', code=403,
                               title='Access denied',
                               message="You don't have permission to access this page.",
                               product_name=_error_ctx()), 403


# =============================================================================
# System Endpoints
# =============================================================================

@app.route('/switch-tenant/<tenant_id>')
def switch_tenant(tenant_id):
    """Switch to a different tenant (only if user has access)."""
    user_id = session.get('user_id')
    if not user_id:
        return redirect('/login')
    from rinq.database.master import get_master_db
    master_db = get_master_db()
    role = master_db.get_user_role_in_tenant(user_id, tenant_id)
    if role:
        session['tenant_id'] = tenant_id
    return redirect('/')


def _status_caller_trusted() -> bool:
    """Who may see the full /health and /info (security check 2026-11-24).

    The internet gets up/down only; /info listed every API endpoint. Trusted =
    a signed-in user, the real bot key, or a request straight to the gunicorn
    socket (no X-Forwarded-For: cron and local scripts).
    """
    from flask import request, session
    from rinq.tenant.middleware import _is_valid_bot_key
    if not request.headers.get('X-Forwarded-For'):
        return True
    if session.get('user_id'):
        return True
    return _is_valid_bot_key(request.headers.get('X-API-Key'))


@app.route('/health')
def health():
    """Health check endpoint. Outsiders get the status only."""
    if not _status_caller_trusted():
        return jsonify({'status': 'healthy'})
    return jsonify({
        'status': 'healthy',
        'bot': config.name,
        'version': config.version,
        'git_hash': config.git_hash,
    })


@app.route('/api/version')
def api_version():
    """Current server build — polled by the client to detect a stale page.

    Lightweight and unauthenticated (just a git hash + deploy time, no
    sensitive data) so a long-open PWA/tab can cheaply check whether it's
    running an out-of-date build and prompt the user to refresh. See issue #7.
    """
    return jsonify({
        'version': config.git_hash or '',
        'deploy_time': config.git_deploy_time or '',
    })


@app.route('/info')
def info():
    """Bot information endpoint. Needs a login or the bot key."""
    if not _status_caller_trusted():
        return jsonify({'error': 'authentication required'}), 401
    return jsonify({
        'name': config.name,
        'description': config.description,
        'version': config.version,
        'emoji': '📞',
        'roles': [
            {'value': 'admin', 'label': 'Admin - Full access including system config'},
        ],
        'endpoints': {
            'web': {
                'GET /': 'Dashboard - phone numbers and forwarding',
                'GET /activity': 'Activity log',
                'GET /recordings': 'Call recordings log',
                'GET /setup': 'Configuration status',
            },
            'api': {
                'GET /api/status': 'Twilio connection status',
                'GET /api/phone-numbers': 'List phone numbers',
                'POST /api/phone-numbers/sync': 'Sync from Twilio',
                'POST /api/phone-numbers/<sid>/forward': 'Update forwarding',
                'GET /api/sip-domains': 'List SIP domains',
                'GET /api/credential-lists': 'List credential lists',
                'POST /api/users': 'Create SIP user (onboarding)',
                'DELETE /api/users/<cred_list>/<cred_sid>': 'Delete SIP user (offboarding)',
                'POST /api/voice/incoming': 'Incoming call handler (from Twilio)',
                'POST /api/voice/voicemail': 'Voicemail handler (from Twilio)',
                'POST /api/test-call': 'Make a test call',
                'GET /api/staff-phones': 'List staff extensions (for PAM)',
                'GET /api/staff-phones/<email>': 'Get staff extension details',
            },
            'system': {
                'GET /health': 'Health check',
                'GET /info': 'Bot information',
            }
        }
    })


# =============================================================================
# Main
# =============================================================================

if __name__ == '__main__':
    print("\n" + "="*50)
    print(f"📞 Hi! I'm {config.product_name}")
    print(f"   {config.description}")
    print(f"   Running on http://localhost:{config.server_port}")
    print("="*50 + "\n")

    app.run(
        host=config.server_host,
        port=config.server_port,
        debug=os.getenv('FLASK_DEBUG', 'False').lower() == 'true'
    )
