# Errors

<!-- TODO: Error handling overview -->
<!-- TODO: Common error scenarios -->

!!! note "API Status"
    Error documentation needs comprehensive coverage of all exception types.

## Error Categories

*[Overview of error types]*

### Database errors

Errors raised by PostgreSQL reach the caller as psycopg raises them, with
the failed query attached as a note (Python 3.11+). A row refused by a
constraint of the model raises a subclass of `psycopg.IntegrityError`;
[Error Handling](../guides/error-handling.md#constraint-violations) lists
them and shows how business code translates them, with
[`violated_constraint`](testing.md#with-a-database).

## Exception Reference

::: half_orm.relation_errors
    options:
      show_source: true

::: half_orm.model_errors
    options:
      show_source: true
