# Error Handling

halfORM raises its own exceptions for what it checks itself: a predicate
that is not a singleton, a row that `ho_get` does not find (see
[Errors](../api/errors.md)). It lets the errors of PostgreSQL
reach you as psycopg raises them. This guide covers the most common of the
latter in business code: an operation refused by a constraint of the model.

## Constraint violations

The model says which rows the database accepts. When an `INSERT`, `UPDATE`
or `DELETE` breaks one of its rules, PostgreSQL refuses it and psycopg
raises a subclass of `psycopg.IntegrityError`:

| Constraint | Exception (`psycopg.errors`) | SQLSTATE | `violated_constraint` kind |
|---|---|---|---|
| `UNIQUE`, primary key | `UniqueViolation` | `23505` | `'unique'` |
| foreign key | `ForeignKeyViolation` | `23503` | `'foreign_key'` |
| `NOT NULL` | `NotNullViolation` | `23502` | `'not_null'` |
| `CHECK` | `CheckViolation` | `23514` | `'check'` |
| `EXCLUDE` | `ExclusionViolation` | `23P01` | `'exclusion'` |

What the refusal is about is in `exc.diag`: `constraint_name`,
`table_name`, `schema_name`, and `column_name` for a `NOT NULL` violation,
whose constraint PostgreSQL leaves unnamed. On Python 3.11 and later, the
query that failed is attached to the exception as a note, shown in the
traceback when nobody catches it; the values are described by their shape,
never disclosed.

### Let the database decide

A rule the model guarantees is not checked again in Python. Checking that
an e-mail is free before inserting it costs a query, and is wrong anyway:
between the check and the insert, another connection can take the e-mail.
Insert, and translate the refusal.

### Translating a refusal

[`violated_constraint(exc)`](../api/testing.md#with-a-database) returns
`(kind, name)` for an integrity error, `None` for any other exception. The
business method turns the constraint it expects into an exception that
means something to its caller, and lets the others through:

```python
import psycopg

from half_orm.relation import transaction
from half_orm.testing import violated_constraint


class EmailAlreadyUsed(Exception):
    "The e-mail address belongs to another user."


class User(blog.get_relation_class('actor.user')):
    @transaction
    def register(self):
        """Insert the user; an e-mail already used is EmailAlreadyUsed."""
        try:
            return self.ho_insert()
        except psycopg.IntegrityError as exc:
            if violated_constraint(exc) == ('unique', 'user_email_key'):
                raise EmailAlreadyUsed from exc
            raise
```

An API route then maps `EmailAlreadyUsed` to its own answer (a 409, a form
error) without knowing about SQLSTATEs. Naming your constraints in the
schema (`CONSTRAINT user_email_key UNIQUE (email)`) keeps the name the code
compares with stable and readable.

### Inside a transaction

A failed statement aborts the transaction it runs in: every statement after
it fails with `InFailedSqlTransaction` until the transaction is rolled
back. To go on after a refusal, the statement must run in a savepoint,
which is what a nested `Transaction` or a method decorated with
`@transaction` opens inside a transaction. That is why `register` above is
decorated: called by a larger unit of work, its refusal rolls back only its
own savepoint, and the caller can handle `EmailAlreadyUsed` and continue.

A constraint declared `DEFERRABLE INITIALLY DEFERRED` is checked at the
COMMIT, not at the statement: its violation is raised on the way out of the
outermost `with Transaction(...)` block (or `@transaction` method), and the
transaction is rolled back.

### Testing

The constraints themselves are tested with the model, with
[`rejected`](../api/testing.md#with-a-database); the translation is tested
with the business method. See [Testing a halfORM
project](testing.md#level-2-business-methods-that-write).
