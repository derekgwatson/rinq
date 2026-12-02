"""Stuart can put a caller through to a named staff member.

On a test call a caller can ask Stuart for someone by name; Tina holds the
caller, rings that person, Stuart briefs them, and they accept or decline
(api/stuart_put_through_routes.py). This flag is the per-person opt-out,
ticked on Admin -> Staff. Default on: everyone in a store's queue can be
asked for unless an admin says otherwise.
"""


def up(conn):
    conn.execute("ALTER TABLE staff_extensions "
                 "ADD COLUMN stuart_put_through INTEGER NOT NULL DEFAULT 1")


def down(conn):
    conn.execute("ALTER TABLE staff_extensions DROP COLUMN stuart_put_through")
