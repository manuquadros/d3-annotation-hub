# Database

Database access goes through the `d3textdb` library. The `ahbackend.db`
package splits that access in two:

- `queries` — read paths. Fetching references, queues, ontology entities,
  triples and properties.
- `operations` — write paths. Saving annotations, creating and updating
  projects, users and proposed entities.

`ahbackend.db` itself re-exports the `d3textdb.schema` models (`Reference`,
`Project`, `EntityAnnotation`, `Relation`, `UserAuth` and the rest), so
callers import the models from `ahbackend.db` rather than reaching into
`d3textdb` directly.

## Schema change

`D3TextDB.__init__` brings a database up to the current models every time one
is opened. `SQLModel.metadata.create_all` supplies whole tables that are
missing, and a fixed sequence of `_migrate_*` methods then runs, each probing
the SQLite catalogue and acting only when what it looks for is absent. The
sequence is held under an advisory lock on a file beside the database
(`_schema_lock`), so an API process and an ingest worker starting cold
together serialise instead of racing each other's DDL. Each step has a test
that builds a database predating the change, opens it, and checks the step
landed.

`create_all` skips a table it already finds, and skips it wholly — columns and
indexes alike. A change expressed only in the model is therefore inert on
every database that already has the table, while the test suite stays green,
because test databases are built fresh. Every schema change needs its own
`_migrate_*` step, and forgetting one fails silently. There is no version
stamp and no rollback: the order is the call order in `__init__`, and a step
is safe to re-run because it checks the catalogue before it acts.

### When to adopt a migration tool

Deferred, deliberately. The additive cases — add a column, add an index — are
the ones these steps handle safely, and while those are all that lands, a
framework costs more than it returns.

Adopt one (Alembic) at whichever of these comes first:

- **The first non-additive change** — a column altered or dropped.
- **The first deployment holding data that cannot be recreated.**

The first trigger sits there because SQLite cannot change a column in place:
there is no `ALTER COLUMN`, and `DROP COLUMN` refuses a column that an index,
a constraint or a view depends on. A non-additive change therefore means the
full table rebuild — rename the original aside, create the replacement, copy
the rows, drop the original — which `_rebuild_table_from_metadata` already
hand-rolls once, for the foreign-key change. A migration tool supplies that
operation tested, as a single call. Hand-rolling it a second time is where
the cost changes character, because a bug in a rebuild destroys data rather
than failing loudly.

On adopting one, fold the existing steps into its history, so the schema has
one account of its past rather than two.

## Queries

::: ahbackend.db.queries
    options:
      filters:
        - "!^annodb$"
        - "!^db_path$"
        - "!^_"

## Operations

::: ahbackend.db.operations
    options:
      filters:
        - "!^annodb$"
        - "!^db_path$"
        - "!^_"
