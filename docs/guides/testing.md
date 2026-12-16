# Testing a halfORM project

A halfORM project is developed from its SQL model: the schema says what the
data is and which rows the database accepts, the relation classes hold the
business code. Its tests fall into four levels, and none of them replaces a
relation with a mock:

| Level | What is tested | Database | Tools |
|---|---|---|---|
| 0. The model | the constraints: a row that breaks one is refused | yes, rolled back | `rejected`, `rollback` |
| 1. Predicates | what a method selects | connected, no query run | `assertConstraintsMatch`, … |
| 2. Business methods that write | what they insert, update, delete, and how they translate a refusal | yes, rolled back | `rollback` |
| 3. External services | that they are called, and when | only through levels 1–2 | a fake, passed as a parameter |

Mocking a relation class gives tests that describe *how* the code calls the
ORM, not what it does: they break as soon as a method composes its predicate
differently, and pass when the query is wrong. A relation is a predicate
(see [A Relation Is a Predicate](../essays/relation-as-predicate.md)): either
look at the predicate, or run it.

The examples use the [Simple Blog](../examples/blog.md) schema and its
classes, with three business methods added below. Each example on this page
is run as written against that schema.

## Setting up: a transaction rolled back per test

Tests that write need a clean database. Rather than creating rows in
fixtures and deleting them afterwards, in foreign-key order, run each test
in a transaction that is rolled back at the end:
[`rollback`](../api/testing.md#with-a-database) does that, whether the test
passes, fails or raises. halfORM does not depend on pytest; the fixture is
yours to write:

```python
# conftest.py
import pytest

from half_orm.testing import rollback

from blog_app import blog


@pytest.fixture
def tx():
    with rollback(blog) as tx:
        yield tx
```

With `unittest`, enter it in `setUp` (Python 3.11+):

```python
from unittest import IsolatedAsyncioTestCase, TestCase

from half_orm.testing import arollback, rollback


class TestPublish(TestCase):
    def setUp(self):
        self.tx = self.enterContext(rollback(blog))


class TestPublishAsync(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await blog.aconnect()
        self.tx = await self.enterAsyncContext(arollback(blog))
```

The transactions of the code under test (`@transaction`, `with
Transaction(...)`) become savepoints of the test's transaction. What that
changes is listed in [What a rolled-back test does not
see](#what-a-rolled-back-test-does-not-see).

## Level 0: the model

The schema says everything about the expected behaviour of the database:
`NOT NULL`, `UNIQUE`, `CHECK`, foreign keys and their `ON DELETE`, defaults,
triggers. Test it when you write it, in the same change as the SQL, without
any business code: a row that breaks a rule is refused, a valid row goes
through.

```python
from half_orm.testing import rejected

from blog_app import Comment, Post, User, blog


def alice():
    "Alice, inserted in the test's transaction."
    return User(name='Alice', email='alice@example.com').ho_insert()


def test_an_email_belongs_to_one_user(tx):
    alice()
    with rejected(blog, constraint='user_email_key'):
        User(name='Alice again', email='alice@example.com').ho_insert()


def test_a_post_has_a_title(tx):
    with rejected(blog, kind='not_null', column='title'):
        Post(content='No title').ho_insert()


def test_a_comment_has_a_known_type(tx):
    with rejected(blog, constraint='comment_comment_type_fkey'):
        Comment(content='Meh.', comment_type='rant').ho_insert()


def test_a_valid_post_goes_through(tx):
    Post(title='Hello', author_id=alice()['id']).ho_insert()


def test_deleting_a_user_deletes_their_posts(tx):
    author_id = alice()['id']
    Post(title='Hello', author_id=author_id).ho_insert()
    User(id=author_id).ho_delete()
    assert Post(author_id=author_id).ho_is_empty()
```

[`rejected`](../api/testing.md#with-a-database) names the constraint
expected to refuse the block (`constraint=`), its kind (`unique`,
`foreign_key`, `not_null`, `check`, `exclusion`), or, for `NOT NULL`, which
PostgreSQL leaves unnamed, the column. It fails when the block goes through,
and when another constraint refuses it, with both names:

```text
AssertionError: rejected by comment_post_id_fkey (foreign_key), expected constraint='comment_comment_type_fkey'
```

The block runs in a savepoint, undone in every case, so the test goes on
after the refusal. Deferred constraints (`DEFERRABLE INITIALLY DEFERRED`),
normally checked at the COMMIT, are checked at the end of the block.

Naming your constraints (`CONSTRAINT post_title_not_blank CHECK (...)`)
makes these tests read like the rule they check, and makes the refusal
easy to translate in the business code. A rule that depends on the
configuration of an instance rather than on the model stays in the code,
and is tested there.

## Level 1: predicates

A method that selects (rights, filters, navigation through `Fkeys`) returns
a predicate. Test the predicate: no query is run, no data is needed, only a
model connected to a database with the schema.

```python
class Post(blog.get_relation_class('blog.post')):
    Fkeys = {
        'rfk_comments': '_reverse_fkey_blog_demo_blog_comment_post_id',
        'fk_author':    'post_author_id_fkey',
    }

    def reviews(self):
        """The reviews of these posts."""
        return self.rfk_comments(comment_type='review')
```

```python
from half_orm.testing import assertConstraintsMatch


def test_reviews_are_the_comments_of_type_review():
    reviews = Post(published=True).reviews()
    assert isinstance(reviews, Comment)
    assertConstraintsMatch(reviews, table='blog.comment',
                           field='comment_type', value='review')
    assertConstraintsMatch(reviews, table='blog.post',
                           field='published', value=True)
```

The second assertion is the one a mock cannot make: the constraint of the
caller (`published=True`) survives the navigation. [Delete Your Repository
Layer](../essays/predicate-locality.md#three-properties-fall-out) shows how
these tests follow the delegation chain, one class at a time; the
assertions are in [Testing utilities](../api/testing.md).

## Level 2: business methods that write

A method that writes runs on a real database, in the test's transaction. It
does not test again what the model guarantees (level 0 did): it tests what
the method adds, and how it translates a refusal for its caller.

```python
import psycopg

from half_orm.relation import transaction
from half_orm.testing import violated_constraint


class EmailAlreadyUsed(Exception):
    "The e-mail address belongs to another user."


class User(blog.get_relation_class('actor.user')):
    ...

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

```python
import pytest


def test_an_email_already_used_is_reported(tx):
    User(name='Alice', email='alice@example.com').register()
    with pytest.raises(EmailAlreadyUsed):
        User(name='Alice again', email='alice@example.com').register()
    assert User(email='alice@example.com').ho_count() == 1
```

`@transaction` is what lets the test (and any caller inside a transaction)
go on after the refusal: the failed `INSERT` aborts the transaction it runs
in, and only the savepoint of `register` is rolled back. Without it, the
last line fails with `InFailedSqlTransaction`. The method does not check
first whether the e-mail is free: the database does, without the race
between the check and the insert. See [Error
Handling](error-handling.md#constraint-violations).

## Level 3: external services

What leaves the database (a notification, an HTTP API, another system) is
the only thing a test fakes. Pass the service as a parameter, rather than
patching a module, and register the call with `after_commit`: a
notification must not announce rows that a rollback takes back.

```python
from half_orm.relation import singleton, transaction
from half_orm.transaction import Transaction


class User(blog.get_relation_class('actor.user')):
    ...

    @singleton
    @transaction
    def publish(self, title, content, notifier):
        """Insert a post and its opening comment; notify once committed."""
        post = self.rfk_posts(title=title, content=content, published=True).ho_insert()
        self.rfk_comments(
            post_id=post['id'], content='First!', comment_type='comment',
        ).ho_insert()
        Transaction(self.ho_model).after_commit(
            lambda: notifier.post_published(post['id']))
        return post
```

```python
class FakeNotifier:
    def __init__(self):
        self.published = []

    def post_published(self, post_id):
        self.published.append(post_id)


def test_publish_opens_the_comments(tx):
    User(name='Alice', email='alice@example.com').register()
    alice = User(email='alice@example.com')
    post = alice.publish('Hello', 'First post', FakeNotifier())
    assert Comment(post_id=post['id'], content='First!').ho_count() == 1


def test_publish_notifies_once_committed(tx):
    notifier = FakeNotifier()
    User(name='Alice', email='alice@example.com').register()
    post = User(email='alice@example.com').publish('Hello', 'First post', notifier)
    assert notifier.published == []         # nothing is committed in a test
    assert len(tx.after_commit) == 1
    tx.after_commit[0]()                     # what the COMMIT would have run
    assert notifier.published == [post['id']]
```

The first test is level 2 and ignores the notifier; the second checks the
call, and that it waits for the COMMIT. In production the caller (a route,
a command) passes the real service.

## What a rolled-back test does not see

- **The COMMIT of the code under test.** Its transactions are savepoints:
  an exception still rolls back to the savepoint, as it would roll back the
  transaction, but nothing is committed. A test cannot check that rows are
  visible from another connection, and a deferred constraint broken by the
  code under test is not checked (use `rejected` for it).
- **`after_commit` callbacks** never run; `tx.after_commit` lists them,
  still after the block. `after_rollback` callbacks run at the end, as for
  any rollback.
- **Another connection.** Isolation covers what goes through the model's
  connection in the test's thread. Code that calls `commit()` on the
  connection itself, another thread, or a second `Model` instance on the
  same database works outside the test's transaction, and its rows stay.
- **An open transaction.** `rollback` opens the outermost transaction and
  refuses (`RuntimeError`) to run inside one, which would decide in its
  place and could commit.
- **Async.** `arollback` works on the model's async connection. A model has
  one, which every `ho_a*` call uses: tasks that the code under test runs
  concurrently on the same model share the test's transaction.

## Appendix: looking at a predicate with `ho_where_display()`

The examples of this section use the `actor.person` and `blog.post` tables
of halfORM's own test database.

`ho_where_display()` lets you inspect the JOIN and WHERE clauses built on a `Relation`
object without triggering any SQL execution. This is the recommended way to assert that
the constraints set on an object match expectations.

### Return value

```python
result = relation.ho_where_display()
```

Returns `None` if no constraint is set, otherwise a dict:

| Key | Type | Content |
|-----|------|---------|
| `'joins'` | `list[str]` | One SQL JOIN string per joined relation |
| `'where'` | `str \| None` | WHERE expression with `%s` placeholders |
| `'values'` | `list[str]` | Values in order (join values first, then where values) |

### Examples

#### Simple field constraint

```python
post = Post(title='Easy')
result = post.ho_where_display()

assert result['where'] == '("title" = %s::text)'
assert result['values'] == ['Easy']
assert result['joins'] == []
```

#### Composite constraint

```python
person = Person(last_name=('ilike', 'la%'), first_name='Gaston')
result = person.ho_where_display()

assert '("last_name" ilike %s' in result['where']
assert '("first_name" = %s' in result['where']
assert 'la%' in result['values']
assert 'Gaston' in result['values']
```

#### FK join constraint

```python
person = Person(last_name='Lagaffe')
posts = person.rfk_posts(title='Easy')
result = posts.ho_where_display()

assert len(result['joins']) == 1          # one JOIN toward actor.person
assert result['where'] == '("title" = %s::text)'
assert 'Lagaffe' in result['values']
assert 'Easy' in result['values']
# join values appear before where values
assert result['values'].index('Lagaffe') < result['values'].index('Easy')
```

#### No constraint

```python
assert Post().ho_where_display() is None
```

### Using `ho_where_display()` in unit tests

```python
from unittest import TestCase

class TestQueryConstruction(TestCase):
    def test_fk_join_is_built(self):
        person = Person(last_name='Lagaffe')
        posts = person.rfk_posts(title='Easy')
        result = posts.ho_where_display()

        self.assertIsNotNone(result)
        self.assertEqual(len(result['joins']), 1)
        self.assertIn('Lagaffe', result['values'])
        self.assertIn('Easy', result['values'])
```