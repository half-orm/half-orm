# halfORM

[![PyPI version](https://img.shields.io/pypi/v/half_orm)](https://pypi.org/project/half-orm/)
[![Python versions](https://img.shields.io/badge/Python-%20≥%203.9-blue)](https://www.python.org)
[![PostgreSQL versions](https://img.shields.io/badge/PostgreSQL-%20≥%209.6-blue)](https://www.postgresql.org)
[![License](https://img.shields.io/pypi/l/half_orm?color=green)](https://pypi.org/project/half-orm/)
[![Tests](https://github.com/half-orm/half-orm/actions/workflows/python-package.yml/badge.svg)](https://github.com/half-orm/half-orm/actions/workflows/python-package.yml)
[![Coverage](https://coveralls.io/repos/github/half-orm/half-orm/badge.svg?branch=main)](https://coveralls.io/github/half-orm/half-orm?branch=main)
[![Downloads](https://static.pepy.tech/badge/half_orm)](https://pepy.tech/project/half_orm)

halfORM is a database-first ORM for PostgreSQL. Your schema lives in the
database; halfORM introspects it at runtime and gives you Python objects to work
with your data. No migrations, no code generation.

**The central idea:** a `Relation` object is a **predicate**. It describes the
logical condition that rows must satisfy to belong to the relation. Its
*extension* — the set of rows currently satisfying the predicate in the
database — is what you read, update, or delete. Why a predicate rather than an
object mapped to a row is argued in
[A Relation Is a Predicate, Not an Object](https://half-orm.github.io/half-orm/dev/essays/relation-as-predicate/).

**Coming from another ORM? Read
[Good practices: habits to leave at the door](https://half-orm.github.io/half-orm/dev/good-practices/)
first.** The habits of an ORM built the other way round (a service layer,
rows as objects, checks in Python, mocked models) still run in halfORM, and
throw away what it offers. One page, thirteen habits, what to do instead:
point your contributors and your coding assistant to it.

## Key features

- **Database-first** — the schema lives in PostgreSQL, not in Python classes.
- **Predicate model** — relations are predicates; set operators (`|`, `&`, `-`)
  compose them before any SQL is sent.
- **FK navigation** — join across tables (and views) by setting FK attributes;
  explicit `Fkeys` dict for views where PostgreSQL stores no FK metadata.
- **Sync + async** — every executor has an `a`-prefixed async counterpart
  (`ho_aselect`, `ho_ainsert`, …).
- **Bulk load** — `ho_copy` / `ho_acopy` for high-throughput inserts via
  PostgreSQL `COPY`.
- **No magic** — queries are built from the predicate you describe and executed
  only when you call an executor. `ho_mogrify()` shows the exact SQL.

## Install

```bash
pip install half_orm
```

Requires **[psycopg 3](https://www.psycopg.org/psycopg3/)** (`psycopg[binary]`).

## Configure

```ini
# ~/.half_orm/blog
[database]
name     = blog
user     = alice
password = secret
host     = localhost
```

## Usage

```python
from half_orm.model import Model
from half_orm.relation_errors import NotFoundError, MultipleRowsError

blog   = Model('blog')
Post   = blog.get_relation_class('blog.post')
Author = blog.get_relation_class('blog.author')

# Insert — returns the inserted row as a dict
alice = Author(
    first_name='Alice', last_name='Martin', email='alice@example.com'
).ho_insert()

# Query — Author(last_name='Martin') is a predicate, not a query
for row in Author(last_name='Martin').ho_select('id', 'email'):
    print(row)

# Get exactly one row
try:
    author = Author(last_name='Martin').ho_get()
except NotFoundError:
    print("no such author")
except MultipleRowsError:
    print("ambiguous — more than one author named Martin")

# FK navigation — no JOIN written by hand
post = Post(id=1)
post.fk_author.set()                         # join all authors
for row in post.ho_select(json_agg={'fk_author': ['first_name', 'last_name']}):
    print(row['fk_author'])                  # {'first_name': 'Alice', 'last_name': 'Martin'}

# Set operators — compose predicates before hitting the database
recent   = Post(created_at=('>', '2024-01-01'))
featured = Post(featured=True)
combined = recent | featured                 # UNION
print(combined.ho_count())

# Update / delete
Author(id=alice['id']).ho_update(email='alice@newdomain.com')
Author(id=alice['id']).ho_delete()
```

## Documentation

- [Learn halfORM in half an hour](https://half-orm.github.io/half-orm/dev/half-an-hour/)
- [Good practices](https://half-orm.github.io/half-orm/dev/good-practices/) — habits
  to leave at the door, coming from another ORM
- [API Reference](https://half-orm.github.io/half-orm/dev/api/)
- [Why database-first](https://half-orm.github.io/half-orm/dev/essays/) — the argument
  behind the design, in six essays
- [Breaking changes](https://half-orm.github.io/half-orm/latest/breaking-changes/) — and
  what to do coming from a 0.x release, all of which were published as Beta
- [Security](https://half-orm.github.io/half-orm/latest/security/) — advisories by
  release line, and how to report a vulnerability
- [What halfORM defends, and what it cannot](https://half-orm.github.io/half-orm/latest/security-model/)

## Extensions

| Extension | Description |
|-----------|-------------|
| [half-orm-dev](https://github.com/half-orm/half-orm-dev) | Development tools — `half_orm dev` project scaffolding, patch management, and schema synchronisation. |

## License

halfORM is licensed under the [GPL-3.0](LICENSE) license.