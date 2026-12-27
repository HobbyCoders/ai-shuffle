"""Pending owner sign-ins of browsers at the remote access address.

One row per sign-in in progress, keyed by the hash of the cookie the browser
holds. ``device_id`` is empty until the account service has confirmed the
owner's account; from then on the row belongs to a device record that waits
for approval. The row is deleted when the browser collects its session, is
refused, or runs out of time. See ``app.core.browser_signin``.
"""
from datetime import datetime, timezone

from app.core.config import settings
from app.core.request_identity import client_network
from app.db.base import get_db
from app.db.device_identity import lock_device_identity


def create_schema(cursor):
    cursor.execute("""CREATE TABLE IF NOT EXISTS owner_browser_signins (
        proof_hash TEXT PRIMARY KEY, instance_id TEXT NOT NULL,
        server_id TEXT NOT NULL, request_id TEXT NOT NULL,
        match_code TEXT NOT NULL, browser_name TEXT NOT NULL,
        client_ip TEXT NOT NULL, created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL, device_id TEXT UNIQUE
    )""")


# Browsers of the owner's account that may wait for approval at once.
MAX_WAITING = 3
# Sign-ins one address may have started and not finished.
MAX_UNFINISHED = 3


class SignInsFull(ValueError):
    """Every waiting place is taken by a browser the owner has not decided on."""


class TooManyOpen(ValueError):
    """This address already has as many unfinished sign-ins as it may."""


def _now():
    return datetime.now(timezone.utc).isoformat()


def reserve(proof_hash, server_id, match_code, browser_name, client_ip, expires_at):
    """Record a sign-in before the account service opens it (``opened``).

    The lock makes the count hold for starts that arrive together.
    """
    with get_db() as conn:
        c = conn.cursor()
        lock_device_identity(c, 'browser-sign-in-starts:' + str(settings.effective_instance_id))
        c.execute("""SELECT client_ip FROM owner_browser_signins
            WHERE instance_id=%s AND device_id IS NULL AND expires_at>%s""",
            (settings.effective_instance_id, _now()))
        network = client_network(client_ip)
        if sum(client_network(row['client_ip']) == network for row in c.fetchall()) >= MAX_UNFINISHED:
            raise TooManyOpen('Several sign-ins from this address are not finished')
        c.execute("""INSERT INTO owner_browser_signins
            (proof_hash, instance_id, server_id, request_id, match_code, browser_name,
             client_ip, created_at, expires_at)
            VALUES (%s,%s,%s,'',%s,%s,%s,%s,%s)""",
            (proof_hash, settings.effective_instance_id, server_id, match_code,
             browser_name, client_ip, _now(), expires_at.isoformat()))


def opened(proof_hash, request_id, expires_at):
    with get_db() as conn:
        conn.cursor().execute("""UPDATE owner_browser_signins SET request_id=%s, expires_at=%s
            WHERE proof_hash=%s AND instance_id=%s""",
            (request_id, expires_at.isoformat(), proof_hash, settings.effective_instance_id))


def get(proof_hash):
    """The live sign-in this browser's cookie proves, or None."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute("""SELECT * FROM owner_browser_signins
            WHERE proof_hash=%s AND instance_id=%s AND expires_at>%s""",
            (proof_hash, settings.effective_instance_id, _now()))
        row = c.fetchone()
        return dict(row) if row else None


def attach_device(cursor, proof_hash, device_id, expires_at):
    """Tie the verified device to its sign-in, inside the enrollment transaction.

    The lock makes sign-ins that finish together take their waiting places one
    after the other, so the last count is the one that holds.
    """
    lock_device_identity(cursor, 'browser-sign-in-places:' + str(settings.effective_instance_id))
    if undecided(cursor) >= MAX_WAITING:
        raise SignInsFull('Other browsers are already waiting for approval')
    cursor.execute("""UPDATE owner_browser_signins SET device_id=%s, expires_at=%s
        WHERE proof_hash=%s AND instance_id=%s AND device_id IS NULL AND expires_at>%s
        RETURNING proof_hash""",
        (device_id, expires_at.isoformat(), proof_hash, settings.effective_instance_id, _now()))
    if not cursor.fetchone():
        raise ValueError('Browser sign-in expired or already used')


def require_live(cursor, device_id):
    """Hold this device's own open sign-in while the owner's approval is stored."""
    cursor.execute("""SELECT proof_hash FROM owner_browser_signins
        WHERE device_id=%s AND instance_id=%s AND expires_at>%s FOR UPDATE""",
        (device_id, settings.effective_instance_id, _now()))
    if not cursor.fetchone():
        raise ValueError('That sign-in has ended. Start again in the browser')


def abandon(proof_hash):
    """End a sign-in no device belongs to yet. False when one does, or it is gone.

    The account service keeps it open until it times out, so the row stays and
    counts towards MAX_UNFINISHED until then. No cookie matches it any more.
    """
    with get_db() as conn:
        c = conn.cursor()
        c.execute("""UPDATE owner_browser_signins SET proof_hash=%s
            WHERE proof_hash=%s AND instance_id=%s AND device_id IS NULL RETURNING proof_hash""",
            ('ended:' + proof_hash, proof_hash, settings.effective_instance_id))
        return c.fetchone() is not None


def remove(proof_hash):
    """Delete one sign-in; returns the row it removed."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute("""DELETE FROM owner_browser_signins
            WHERE proof_hash=%s AND instance_id=%s RETURNING *""",
            (proof_hash, settings.effective_instance_id))
        row = c.fetchone()
        return dict(row) if row else None


def remove_expired():
    """Delete this worker's timed-out sign-ins; returns them."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute("""DELETE FROM owner_browser_signins
            WHERE instance_id=%s AND expires_at<=%s RETURNING *""",
            (settings.effective_instance_id, _now()))
        return [dict(row) for row in c.fetchall()]


def waiting():
    """Sign-ins whose account is verified, by device id, with the owner's ``decision``.

    A denied or revoked one is over, although its row stays until the browser
    comes back to learn that, or its time runs out.
    """
    with get_db() as conn:
        return _waiting(conn.cursor())


def _waiting(cursor):
    cursor.execute("""SELECT s.*, f.decision FROM owner_browser_signins s
        JOIN paired_clients p ON p.device_id=s.device_id AND p.revoked_at IS NULL
        JOIN mobile_worker_confirmations f ON f.server_id=s.server_id
            AND f.device_id=s.device_id AND f.paired_client_id=p.id
        WHERE s.instance_id=%s AND s.expires_at>%s AND f.decision<>'denied'""",
        (settings.effective_instance_id, _now()))
    return {row['device_id']: dict(row) for row in cursor.fetchall()}


def undecided(cursor):
    """How many browsers hold a waiting place: those the owner has not decided on."""
    return sum(row['decision'] != 'approved' for row in _waiting(cursor).values())


def places_left():
    with get_db() as conn:
        return undecided(conn.cursor()) < MAX_WAITING


def collect(proof_hash, owner, session_token_hash, expires_at):
    """Turn an approved sign-in into a session, once. False when it no longer may.

    Locks the device as decisions and revocation do, so an approval withdrawn
    or a device revoked at the same moment always wins.
    """
    with get_db() as conn:
        c = conn.cursor()
        c.execute('SELECT * FROM paired_clients WHERE id=%s FOR UPDATE', (owner['paired_client_id'],))
        client = c.fetchone()
        c.execute('SELECT * FROM mobile_devices WHERE device_id=%s FOR UPDATE', (owner['device_id'],))
        device = c.fetchone()
        c.execute("""SELECT decision, mobile_record_id FROM mobile_worker_confirmations
            WHERE server_id=%s AND device_id=%s AND paired_client_id=%s""",
            (owner['server_id'], owner['device_id'], owner['paired_client_id']))
        decision = c.fetchone()
        if (not client or not device or client['revoked_at'] or device['revoked_at']
                or not decision or decision['decision'] != 'approved'
                or decision['mobile_record_id'] != device['id']):
            return False
        c.execute("""DELETE FROM owner_browser_signins
            WHERE proof_hash=%s AND instance_id=%s AND device_id=%s AND expires_at>%s
            RETURNING proof_hash""",
            (proof_hash, settings.effective_instance_id, owner['device_id'], _now()))
        if not c.fetchone():
            return False
        c.execute('UPDATE mobile_devices SET api_key_expires_at=%s WHERE id=%s',
                  (expires_at.isoformat(), device['id']))
        c.execute("""UPDATE paired_clients SET session_token_hash=%s, session_expires_at=%s,
            updated_at=%s WHERE id=%s""",
            (session_token_hash, expires_at.isoformat(), _now(), client['id']))
        return True


def account_browser(*, session_token_hash=None, device_id=None):
    """An unrevoked browser that signed in with the account, or None.

    A plain lookup, never an authorization check: sign-out must work while
    the account service is unreachable.
    """
    column, value = (('p.session_token_hash', session_token_hash) if session_token_hash is not None
                     else ('p.device_id', device_id))
    with get_db() as conn:
        c = conn.cursor()
        c.execute(f"""SELECT a.* FROM paired_clients p
            JOIN mobile_worker_authorizations a ON a.paired_client_id=p.id
            WHERE {column}=%s AND p.platform='browser' AND p.revoked_at IS NULL""", (value,))
        row = c.fetchone()
        return dict(row) if row else None
