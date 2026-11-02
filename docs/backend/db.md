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
