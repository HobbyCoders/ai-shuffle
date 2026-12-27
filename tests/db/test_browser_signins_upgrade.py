"""An edit to the browser sign-in table alone must reach existing installs (#2264).

``init_database`` skips the migration pass while the stored fingerprint matches
this build's, so ``app/db/browser_signins.py`` must be part of it.
"""
from app.db import browser_signins, database


def test_existing_install_gains_the_sign_in_table(mock_db, monkeypatch):
    original, mine = database.Path.read_bytes, database.Path(browser_signins.__file__)
    with monkeypatch.context() as patched:
        patched.setattr(database.Path, "read_bytes",
                        lambda path: b"previous build" if path == mine else original(path))
        previous = database.migrations_fingerprint()
    assert previous != database.migrations_fingerprint()

    database.init_database()
    mock_db.execute("DROP TABLE owner_browser_signins")
    mock_db.execute("UPDATE system_settings SET value=? WHERE key=?", (previous, database.MIGRATIONS_FINGERPRINT_KEY))
    mock_db.commit()
    database.init_database()  # The upgrade boot.
    assert mock_db.execute("SELECT COUNT(*) FROM owner_browser_signins").fetchone()[0] == 0
