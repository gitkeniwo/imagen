"""Schema version stamped into ``PRAGMA user_version`` by ``db.init_storage``.

Shared by ``app.db`` (which writes it once a start-up migration has fully
completed) and ``app.library`` (which reads it before ``app.db`` is imported to
decide whether the daily backup must be taken *before* migrating). Kept in its
own module so ``app.library`` never imports ``app.db``.

Bump it whenever ``db._migrate`` gains a step that rewrites or moves existing
data (not for new tables, columns, indexes or triggers): a library stamped
with an older value then gets its daily backup synchronously, before that
migration runs, instead of in the background after start-up.
"""

SCHEMA_VERSION = 1
