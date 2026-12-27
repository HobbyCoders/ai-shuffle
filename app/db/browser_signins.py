"""Browsers signing in at the remote access address, and phones waiting for approval.

One row per sign-in in progress, keyed by the hash of the cookie the browser
holds. ``device_id`` is empty until the account service has confirmed the
owner's account; from then on the row belongs to a device record that waits
for approval. The row is deleted when the browser collects its session, is
refused, or runs out of time. See ``app.core.browser_signin``.

A new phone waits in the same table and takes the same places. It has its own
key already, so its row only says that it asks now, and with which code: the
row goes when the owner decides, or some time after the phone stopped asking.
The phone keeps its device record and can ask again (``ask``).
"""
from datetime import datetime, timedelta, timezone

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


# Browsers and phones of the owner's account that may wait for approval at once.
MAX_WAITING = 3
# Sign-ins one address may have started and not finished.
MAX_UNFINISHED = 3
# A phone rings the owner's bell once, and again after this time without a decision.
# Apps up to 1.3.10 also ask while they refresh push registrations in the background.
TELL_AGAIN = timedelta(days=1)
# Row key of a waiting phone. A browser's is a hash, so the two never meet.
PHONE = 'phone:'
# What the owner decided about the key a device holds now (a confirmations row
# ``f`` joined to its device ``d``). A decision about an earlier key does not
# count for a new one; a denial always does.
DECISION = """CASE WHEN f.decision='denied' OR f.mobile_record_id=d.id
    THEN f.decision ELSE 'pending' END"""


class SignInsFull(ValueError):
    """Every waiting place is taken by a device the owner has not decided on."""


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
        raise SignInsFull('Other devices are already waiting for approval')
    cursor.execute("""UPDATE owner_browser_signins SET device_id=%s, expires_at=%s
        WHERE proof_hash=%s AND instance_id=%s AND device_id IS NULL AND expires_at>%s
        RETURNING proof_hash""",
        (device_id, expires_at.isoformat(), proof_hash, settings.effective_instance_id, _now()))
    if not cursor.fetchone():
        raise ValueError('Browser sign-in expired or already used')


def ask(owner, match_code, client_ip, expires_at):
    """Let a phone that needs a decision wait, or keep the place it has.

    Returns the row and whether to tell the owner now, or None when it needs no
    decision any more. The code belongs to the key the phone holds
    (``request_id``), so a code the owner has seen never stands for another key.
    """
    device_id = owner['device_id']
    with get_db() as conn:
        c = conn.cursor()
        # Locked as a decision and a revocation lock it, so neither is missed.
        c.execute('SELECT * FROM paired_clients WHERE id=%s FOR UPDATE', (owner['paired_client_id'],))
        client = c.fetchone()
        c.execute(f"""SELECT d.api_key_hash, d.revoked_at, {DECISION} AS decision FROM mobile_devices d
            LEFT JOIN mobile_worker_confirmations f ON f.server_id=%s
                AND f.device_id=d.device_id AND f.paired_client_id=d.paired_client_id
            WHERE d.device_id=%s AND d.paired_client_id=%s""",
            (owner['server_id'], device_id, owner['paired_client_id']))
        device = c.fetchone()
        if (not client or not device or client['revoked_at'] or device['revoked_at']
                or device['decision'] != 'pending'):
            return None
        lock_device_identity(c, 'browser-sign-in-places:' + str(settings.effective_instance_id))
        held = _waiting(c).get(device_id)
        if held and held['request_id'] == device['api_key_hash']:
            match_code = held['match_code']
        if not held and undecided(c) >= MAX_WAITING:
            raise SignInsFull('Other devices are already waiting for approval')
        leave_place(c, device_id)
        c.execute("""INSERT INTO owner_browser_signins
            (proof_hash, instance_id, server_id, request_id, match_code, browser_name,
             client_ip, created_at, expires_at, device_id)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
            (PHONE + device_id, settings.effective_instance_id, owner['server_id'], device['api_key_hash'],
             match_code, client['device_name'], client_ip, held['created_at'] if held else _now(),
             expires_at.isoformat(), device_id))
        return dict(c.fetchone()), _tell_owner_now(c, owner)


def _tell_owner_now(cursor, owner):
    now = datetime.now(timezone.utc)
    # A phone without a stored decision gets one for no record: still undecided.
    cursor.execute("""INSERT INTO mobile_worker_confirmations
        (server_id, device_id, paired_client_id, decision, mobile_record_id, decided_at, owner_told_at)
        VALUES (%s,%s,%s,'pending','',%s,%s)
        ON CONFLICT(server_id, device_id, paired_client_id) DO UPDATE SET owner_told_at=excluded.owner_told_at
        WHERE mobile_worker_confirmations.owner_told_at IS NULL OR mobile_worker_confirmations.owner_told_at<=%s
        RETURNING owner_told_at""",
        (owner['server_id'], owner['device_id'], owner['paired_client_id'], now.isoformat(), now.isoformat(),
         (now - TELL_AGAIN).isoformat()))
    return cursor.fetchone() is not None


def leave_place(cursor, device_id):
    """A phone stops waiting. A browser's row stays until the browser learns the outcome."""
    cursor.execute('DELETE FROM owner_browser_signins WHERE proof_hash=%s', (PHONE + device_id,))


def require_live(cursor, device_id, match_code=None):
    """Hold this device's own open request while the owner's approval is stored.

    With ``match_code``, it must be the request that shows this code.
    """
    cursor.execute("""SELECT match_code FROM owner_browser_signins
        WHERE device_id=%s AND instance_id=%s AND expires_at>%s FOR UPDATE""",
        (device_id, settings.effective_instance_id, _now()))
    row = cursor.fetchone()
    if not row or (match_code is not None and row['match_code'] != match_code):
        raise ValueError('This request has ended or changed. Check the current one before you allow it.')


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
    """Waiting browsers and phones, by device id, with the owner's ``decision``.

    A denied or revoked one is over, although its row stays until the browser
    comes back to learn that, or its time runs out.
    """
    with get_db() as conn:
        return _waiting(conn.cursor())


def _waiting(cursor):
    cursor.execute(f"""SELECT s.*, {DECISION} AS decision FROM owner_browser_signins s
        JOIN paired_clients p ON p.device_id=s.device_id AND p.revoked_at IS NULL
        JOIN mobile_devices d ON d.device_id=s.device_id
        LEFT JOIN mobile_worker_confirmations f ON f.server_id=s.server_id
            AND f.device_id=s.device_id AND f.paired_client_id=p.id
        WHERE s.instance_id=%s AND s.expires_at>%s""",
        (settings.effective_instance_id, _now()))
    return {row['device_id']: dict(row) for row in cursor.fetchall() if row['decision'] != 'denied'}


def undecided(cursor):
    """How many devices hold a waiting place: those the owner has not decided on."""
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
