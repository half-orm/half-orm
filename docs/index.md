# halfORM

[![PyPI version](https://img.shields.io/pypi/v/half_orm)](https://pypi.org/project/half-orm/)
[![Python versions](https://img.shields.io/badge/Python-%20≥%203.7-blue)](https://www.python.org)
[![PostgreSQL versions](https://img.shields.io/badge/PostgreSQL-%20≥%209.6-blue)](https://www.postgresql.org)
[![License](https://img.shields.io/pypi/l/half_orm?color=green)](https://pypi.org/project/half-orm/)
[![Tests](https://github.com/half-orm/half-orm/actions/workflows/python-package.yml/badge.svg)](https://github.com/half-orm/half-orm/actions/workflows/python-package.yml)

halfORM is a database-first ORM for PostgreSQL. Your schema lives in the
database; halfORM introspects it at runtime and gives you Python objects to work
with your data. No migrations, no code generation.

**The central idea:** a `Relation` object is a **predicate**. It describes the
logical condition that rows must satisfy to belong to the relation. Its
*extension* — the set of rows that currently satisfy the predicate in the
database — is what you read, update, or delete. Why a predicate rather than an
object mapped to a row is argued in
[A Relation Is a Predicate, Not an Object](essays/relation-as-predicate.md).

!!! tip "Coming from another ORM? Read this first"
    [Good practices: habits to leave at the door](good-practices.md). The
    habits of an ORM built the other way round (a service layer, rows as
    objects, checks in Python, mocked models) still run in halfORM, and throw
    away what it offers. One page, thirteen habits, what to do instead: point
    your contributors and your coding assistant to it.

<!--
  Filled in by hooks/security_notice.py, from the advisory page for the line
  being built, and removed when that line has no advisory. Nothing here needs
  editing to raise or drop the notice -- writing or deleting
  docs/security-<major>.<minor>.md is what does it.
-->
<!-- security-notice -->

<!--
  Filled in by hooks/breaking_changes.py when the release line being built is
  one that introduced breaking changes, and left empty when it is not. Each
  published version of the site is its own build, so this speaks about the
  release the reader came for.
-->
<!-- breaking-changes-notice -->

## Install

```bash
pip install half_orm
```

## Configure

```ini
# ~/.half_orm/blog
[database]
name = blog
user = alice
password = secret
host = localhost
```

## Usage

```python
from half_orm.model import Model

blog = Model('blog')
Post   = blog.get_relation_class('blog.post')
Author = blog.get_relation_class('blog.author')

# Insert
alice = Author(
    first_name='Alice', last_name='Martin', email='alice@example.com'
).ho_insert()

# Query — Author(last_name='Martin') is the predicate "is an author named Martin"
for row in Author(last_name='Martin').ho_select('id', 'email'):
    print(row)

# Update a singleton (predicate identifies exactly one row)
Author(id=alice['id']).ho_assert_is_singleton().ho_update(email='alice@newdomain.com')

# Delete
Author(id=alice['id']).ho_assert_is_singleton().ho_delete()
```

## Learn more

- [Learn halfORM in half an hour](half-an-hour.md) — everything you need, in order
- [Good practices](good-practices.md) — habits to leave at the door, coming from another ORM
- [Why database-first](essays/index.md) — the argument behind the design, in six essays
- [API Reference](api/relation.md) — every method in detail
- [Breaking changes](breaking-changes.md) — what each release requires you to change, and what to do coming from 0.x
- [Security](security.md) — advisories by release line, and how to report a vulnerability
- [What halfORM defends](security-model.md) — what it checks for you, and what your application must handle

## Extensions

| Extension | Description |
|-----------|-------------|
| [half-orm-dev](https://half-orm.github.io/half-orm-dev/) | Development tools — `half_orm dev` project scaffolding, patch management, and schema synchronisation. |

