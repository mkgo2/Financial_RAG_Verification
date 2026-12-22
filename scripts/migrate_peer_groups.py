"""Add company_peer_groups to an existing capstone.db - no full rebuild.

load_sql.py builds the table from scratch, but rebuilding the whole database to add
ten rows means re-reading every filing and re-uploading 150 MB to Drive. This script
applies the same change to a database that already exists, and is idempotent: run it
twice and the second run reports "already current".

GROUPS is read out of load_sql.py by parsing the file, not by importing it - importing
would run the whole build. So there is still exactly one definition of the study design
(D-57); edit it in load_sql.py and re-run this.

    python scripts/migrate_peer_groups.py
"""

import ast
import io
import os
import sqlite3

HERE = os.path.dirname(os.path.abspath(__file__))

# ROOT the way every other script resolves it, because the database this has to migrate
# is the one the pipeline READS, and on Colab that is Drive rather than the clone. The
# first version hardcoded the clone's data/ and so could not reach Drive's copy at all -
# which is exactly where the un-migrated database was.
#
# Deliberately no drive.mount() here: `!python script.py` is a subprocess with no IPython
# kernel, and mount() needs one. Mount from a notebook cell; this then uses it.
try:
    import google.colab  # noqa: F401
    ROOT = os.environ.get("CAPSTONE_ROOT") or "/content/drive/MyDrive/capstone"
except ImportError:
    ROOT = os.environ.get("CAPSTONE_ROOT") or os.path.dirname(HERE)

DB_PATH  = os.environ.get("CAPSTONE_DB") or os.path.join(ROOT, "data", "capstone.db")
LOAD_SQL = os.path.join(HERE, "load_sql.py")

DDL = """
CREATE TABLE company_peer_groups (
    ticker        TEXT NOT NULL REFERENCES companies(ticker),
    peer_group    TEXT NOT NULL,
    primary_group INTEGER NOT NULL,            -- 0/1: the label in companies.peer_group
    PRIMARY KEY (ticker, peer_group)
);

CREATE INDEX ix_peer_group ON company_peer_groups (peer_group);
"""


def read_groups(path):
    """Pull the GROUPS literal out of load_sql.py without executing the module."""
    tree = ast.parse(io.open(path, encoding="utf-8").read())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                getattr(t, "id", None) == "GROUPS" for t in node.targets):
            return ast.literal_eval(node.value)
    raise SystemExit(f"no GROUPS assignment found in {path}")


groups = read_groups(LOAD_SQL)
if not os.path.exists(DB_PATH):
    raise SystemExit(
        f"no database at {DB_PATH}\n"
        "On Colab, mount Drive from a notebook cell first, or set CAPSTONE_ROOT.\n"
        "To migrate a database somewhere else, set CAPSTONE_DB to its full path.")
print(f"migrating {DB_PATH}")
conn = sqlite3.connect(os.path.abspath(DB_PATH))
conn.execute("PRAGMA foreign_keys = ON")

tickers = [r[0] for r in conn.execute("SELECT ticker FROM companies ORDER BY ticker")]
missing = sorted(set(tickers) - set(groups))
assert not missing, f"add these tickers to GROUPS in load_sql.py: {missing}"

exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                      "AND name = 'company_peer_groups'").fetchone()
if exists:
    conn.executescript("DROP INDEX IF EXISTS ix_peer_group; "
                       "DROP TABLE company_peer_groups;")
conn.executescript(DDL)

rows = [(t, g, int(i == 0)) for t in tickers for i, g in enumerate(groups[t])]
conn.executemany("INSERT INTO company_peer_groups VALUES (?, ?, ?)", rows)

# companies.peer_group keeps holding the primary, so one-label callers still work.
conn.executemany("UPDATE companies SET peer_group = ? WHERE ticker = ?",
                 [(groups[t][0], t) for t in tickers])
conn.commit()

print(f"company_peer_groups: {len(rows)} memberships across {len(tickers)} companies"
      + (" (rebuilt)" if exists else ""))
for g, members in conn.execute(
        """SELECT peer_group, GROUP_CONCAT(ticker, ', ')
           FROM (SELECT * FROM company_peer_groups ORDER BY ticker)
           GROUP BY peer_group ORDER BY peer_group"""):
    print(f"  {g:22} {members}")

bad = conn.execute("""SELECT ticker FROM company_peer_groups
                      GROUP BY 1 HAVING SUM(primary_group) != 1""").fetchall()
assert not bad, f"companies without exactly one primary group: {bad}"
print("Every company has exactly one primary group")
conn.close()
