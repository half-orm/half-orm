# Good practices: habits to leave at the door

Most developers come to halfORM from an ORM built the other way round: the
application owns the schema, objects stand for rows, a session tracks them,
and a layer of services holds the queries. Those habits come along, and they
still run in halfORM. They just throw away what it offers, and some of them
give wrong results without any error.

This page lists them, one per section: the habit, why one has it, what to
do here, and where the reference documentation develops it. It is short on
purpose. Point your contributors to it, and the instructions of your coding
assistant: an assistant has the same habits, learned from the same code.

The examples use the [Simple Blog](examples/blog.md) schema: `actor.user`,
`blog.post`, `blog.comment`, `blog.comment_type`.

## In short

The thirteen habits, one line each. The block is ready to paste into the
instructions your coding assistant reads in your project (`AGENTS.md`, the
common convention, or `CLAUDE.md` for Claude Code): these files are loaded
at the start of every session, while a link is followed only when the
assistant thinks of it, if it can. The link gives it the reasons and the
examples.

```markdown
This project uses halfORM. Follow its good practices:
https://half-orm.github.io/half-orm/latest/good-practices/

1. Put queries on the relation class they describe, not in a service layer.
2. Write your business code in the relation classes; they are not plumbing.
3. A relation is a set: write methods for any set, navigate instead of looping.
4. Write by predicate; don't read rows to update or delete them one by one.
5. Let the database refuse; translate the refusal, don't check beforehand.
6. A rule about the data goes in the schema, and is tested there.
7. Nothing is implicit: group writes with `@transaction`.
8. Side effects wait for the COMMIT: `after_commit`.
9. `None` means "not provided"; SQL NULL is written `NULL`.
10. Don't mock relations: test the predicate, or run it on a real database.
11. Aggregates and complex queries go in a view or a function.
12. Name the foreign keys you use (`Fkeys`, `fk_` / `rfk_`).
13. The schema changes in SQL, never from Python.
```

For tools that read documentation sites, this one has an index at
[`llms.txt`](https://half-orm.github.io/half-orm/latest/llms.txt).

## 1. No repository layer

**The habit.** Queries go in a `PostService` or a `PostRepository`, and the
model classes stay thin. In a classical ORM, that is the right call: an
entity is a proxy tied to a session, and query logic on it depends on
whether it is attached, loaded, expired.

**Here.** A relation class is a stateless predicate, with nothing of the
kind to be wrong about. A query that describes posts is a method of `Post`;
one that needs comments delegates to `Comment`. No join condition is
written, and each class only knows its neighbours.

```python
class Post(blog.get_relation_class('blog.post')):
    def reviews(self):
        """The reviews of these posts."""
        return self.rfk_comments(comment_type='review')
```

See [Delete Your Repository Layer](essays/predicate-locality.md).

## 2. The relation classes are where your code goes

**The habit.** The class halfORM builds from a table looks like
infrastructure, a mapping of the columns: you subclass it as little as
possible, or not at all, and the business code lives elsewhere.

**Here.** The class you get from `get_relation_class` and subclass *is*
the place for business methods, `Fkeys` aliases and `@singleton` guards:
everything that is about that relation.

If the Python package of your project is generated from the database, by
[half-orm-dev](https://half-orm.github.io/half-orm-dev/) for instance (a
tool for projects developed from their SQL schema, which writes one module
per table), the same holds, with one constraint: each module is rewritten
whenever the schema changes, except the zones between the lines
`#>>> PLACE YOUR CODE BELOW THIS LINE` and `#<<< PLACE YOUR CODE ABOVE THIS
LINE`. Everything you write goes between them; anything outside is
overwritten without warning.

## 3. A relation is a set, not a row

**The habit.** Fetch a list of ids, then loop over them, querying each
time; write methods that take a `post_id`.

**Here.** `Post(published=True)` is the set of published posts, and
`Post(id=x)` a set of at most one. A method on `Post` works on whatever set
`self` is, one post or all of them, and navigation builds one query with
joins:

```python
# ✗ one query per post
for post in Post(published=True).ho_select('id'):
    for comment in Comment(post_id=post['id']).ho_select():
        ...

# ✓ one query
for comment in Post(published=True).rfk_comments().ho_select():
    ...
```

When a method needs exactly one row, say so with
[`@singleton`](api/relation.md#half_orm.relation.singleton): checked on the
predicate, without a query. See [A Relation Is a
Predicate](essays/relation-as-predicate.md) and [You Can't Have an N+1
Problem](essays/navigation-is-a-join.md).

## 4. Write by predicate

**The habit.** Load the rows, change them, save them back.

**Here.** There is nothing to load and nothing to save: `ho_update` and
`ho_delete` apply to the set the predicate denotes, in one statement.

```python
# ✗ one UPDATE per row, after a SELECT
for post in Post(author_id=author_id).ho_select('id'):
    Post(id=post['id']).ho_update(published=True)

# ✓ one UPDATE
Post(author_id=author_id).ho_update(published=True)
```

An unconstrained `Post()` refuses to update or delete the whole table
unless you pass `update_all=True` / `delete_all=True`.

## 5. Let the database refuse

**The habit.** Check first: is this e-mail free? does this post exist? then
insert.

**Here.** The check costs a query and is wrong anyway: another connection
can take the e-mail between the check and the insert. Insert, and translate
the refusal into what it means for your caller, in a method decorated with
`@transaction` so that the refusal leaves an enclosing transaction usable:

```python
from half_orm.relation import transaction
from half_orm.testing import violated_constraint


class User(blog.get_relation_class('actor.user')):
    @transaction
    def register(self):
        try:
            return self.ho_insert()
        except psycopg.IntegrityError as exc:
            if violated_constraint(exc) == ('unique', 'user_email_key'):
                raise EmailAlreadyUsed from exc
            raise
```

See [Error Handling](guides/error-handling.md#constraint-violations).

## 6. Rules about the data belong to the schema

**The habit.** Validate in Python: the title must not be blank, the end
after the start, the type one of three values.

**Here.** Say it in the schema (`NOT NULL`, `CHECK`, `UNIQUE`, a foreign key
to a lookup table, `EXCLUDE`): every client of the database obeys it, and
the code no longer checks it. Name the constraint, test it when you write
it, without business code:

```python
from half_orm.testing import rejected

with rejected(blog, kind='not_null', column='title'):
    Post(content='No title').ho_insert()
```

What depends on the configuration of an instance, not on the model, stays
in the code. See [Testing, level 0](guides/testing.md#level-0-the-model).

## 7. Nothing is implicit: group writes yourself

**The habit.** A session or a request-wide transaction wraps the work, and
a `flush` or `commit` happens somewhere at the end.

**Here.** There is no session. The connection is in autocommit: each
`ho_insert`, `ho_update`, `ho_delete` commits on its own. Writes that must
succeed or fail together go in one method decorated with `@transaction`
(or a `with Transaction(model):` block); nested ones become savepoints.

```python
class User(blog.get_relation_class('actor.user')):
    @singleton
    @transaction
    def publish(self, title, content):
        post = self.rfk_posts(title=title, content=content).ho_insert()
        self.rfk_comments(post_id=post['id'], content='First!').ho_insert()
        return post
```

See [Transactions](half-an-hour.md#10-transactions-5-min).

## 8. Side effects wait for the COMMIT

**The habit.** Send the notification, evict the cache, call the webhook
right after the insert.

**Here.** Inside a transaction, the insert is not a fact until the COMMIT:
a rollback takes it back, and the e-mail is already gone. Register the side
effect with `after_commit`; it runs once the outermost transaction has
committed, and never if it rolls back.

```python
Transaction(self.ho_model).after_commit(
    lambda: notifier.post_published(post['id']))
```

See [Transaction](api/transaction.md#work-that-must-wait-for-the-commit).

## 9. `None` is not NULL

**The habit.** `None` is Python's NULL, so `field=None` means `IS NULL`, and
writing back the `None` you read clears the column.

**Here.** `None` means "not provided", in every method: no filter in a
predicate, the column left out by `ho_insert` (its `DEFAULT` applies), the
column left unchanged by `ho_update`. SQL NULL is written `NULL`:

```python
from half_orm.null import NULL

Post(author_id=None)   # every post: author_id is not filtered
Post(author_id=NULL)   # posts without an author
```

What `ho_select` returns as `None` is a NULL; writing it back, or a JSON
`null`, clears nothing. See [NULL vs
None](fundamentals.md#null-vs-none-a-crucial-distinction).

## 10. Don't mock relations

**The habit.** Replace the relation classes with mocks so that tests run
without a database.

**Here.** Such tests describe how the code calls the ORM: they break when a
method composes its predicate differently, and pass when the query is
wrong. Test what a method selects by looking at the predicate (no query
run); test what it writes on a real database, in a transaction rolled back
at the end; fake only external services, passed as parameters. See
[Testing a halfORM project](guides/testing.md).

## 11. Aggregates go in a view or a function

**The habit.** Count or sum in Python over fetched rows, or paste raw SQL
into the code wherever it is needed.

**Here.** halfORM has no `GROUP BY`. A view is a relation like any other,
which every client of the database shares; a function is called from the
relation class it is about, through `ho_model`:

```python
class Post(blog.get_relation_class('blog.post')):
    def trending(self, days):
        return self.ho_model.execute_function('blog.get_trending_posts', days)
```

See [When to use SQL views](fundamentals.md#when-to-use-sql-views) and
[Where halfORM loses](essays/comparison.md#where-halform-loses-scalar-aggregation).

## 12. Name the foreign keys you use

**The habit.** Use the generated names as they come
(`_reverse_fkey_blog_demo_blog_post_author_id`), or put off naming them.

**Here.** Alias them once, in the `Fkeys` of the class, with `fk_` for a
foreign key followed from the relation that holds it and `rfk_` the other
way, plural when it leads to many rows. `print(Post())` gives the template
to paste.

```python
class Post(blog.get_relation_class('blog.post')):
    Fkeys = {
        'fk_author':    'post_author_id_fkey',
        'rfk_comments': '_reverse_fkey_blog_demo_blog_comment_post_id',
    }
```

See [Naming FK attributes](half-an-hour.md#naming-fk-attributes).

## 13. The schema changes in SQL

**The habit.** Change a model class and let a tool generate the migration.

**Here.** The database owns the schema; halfORM reads it at startup and
never declares a column. A change is plain SQL, kept under version control
with the code that uses it and the tests of the new constraints.
[half-orm-dev](https://half-orm.github.io/half-orm-dev/) is a tool built
on this idea: each change of the schema is a set of SQL files, a *patch*,
that it applies, tests and releases. See
[Git Is the Migration Tool](essays/git-is-the-migration-tool.md).
