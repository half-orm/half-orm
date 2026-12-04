# Relation

A `Relation` object is a **predicate** — it describes the logical condition
that rows must satisfy to belong to the relation. Its *extension* is the set
of rows currently satisfying that predicate in the database.

Instantiating with keyword arguments specialises the predicate. **No SQL is
executed** until you call an executor method.

```python
Author()                          # tautology — the whole table
Author(last_name='Martin')        # subset: "is an author named Martin"
Author(last_name='Martin', id=42) # at most one row
```

**Executors** (`ho_select`, `ho_get`, `ho_insert`, `ho_update`, `ho_delete`,
`ho_count`, `ho_is_empty`) execute SQL immediately and return results.
**Introspection** methods (`ho_assert_is_singleton`, `ho_is_set`,
`ho_where_display`, `ho_mogrify`) inspect or assert on the predicate without
touching the database.
The module-level helper `ho_list(*relations)` combines multiple relations
into a single OR predicate for efficient membership testing.

See [Learn halfORM in half an hour](../half-an-hour.md) for a full walkthrough.

---

## Executors

These methods execute SQL immediately and return results.

::: half_orm.relation.Relation.ho_insert
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

::: half_orm.relation.Relation.ho_get
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

!!! note "Exact-match guarantee"
    `ho_get()` raises :exc:`~half_orm.relation_errors.NotFoundError` when no
    row matches and :exc:`~half_orm.relation_errors.MultipleRowsError` when
    more than one row matches.  Both inherit from
    :exc:`~half_orm.relation_errors.ExpectedOneError` so existing
    `except ExpectedOneError` clauses continue to work.

    ```python
    from half_orm.relation_errors import NotFoundError, MultipleRowsError

    last_name='Martin'
    try:
        row = Author(last_name=last_name).ho_get()
    except NotFoundError:
        print("no such author")
    except MultipleRowsError as e:
        print(f"Ambiguous: more than one {last_name} found in authors")
    ```

::: half_orm.relation.Relation.ho_select
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

!!! note "json_agg: FK direction determines the return type"
    When using the `json_agg` parameter, the type of each aggregated value
    depends on the FK direction:

    | FK type | Condition | Return value |
    |---|---|---|
    | Reverse (one-to-many) | no UNIQUE/PK on FK columns | `list` of dicts (`[]` if empty) |
    | Reverse (one-to-one) | FK columns have UNIQUE or PK | `dict` or `None` |
    | Direct (many-to-one) | — | `dict` or `None` |

    ```python
    # Reverse FK, non-unique — author → posts (list)
    alice = Author(last_name='Martin')
    alice.rfk_posts.set()              # join all posts
    for row in alice.ho_select(json_agg={'rfk_posts': ['title']}):
        print(row['rfk_posts'])    # [{'title': '...'}, ...]

    # Direct FK — post → author (dict)
    post = Post(title='Hello')
    post.fk_author.set()               # join all authors
    for row in post.ho_select(json_agg={'fk_author': ['last_name']}):
        print(row['fk_author'])    # {'last_name': 'Martin'}

    # Chained FK (A ← B → C) — aggregate the leaf relation's data
    # For each post, collect the persons who commented on it.
    # post ← comment → person  (comment is the junction)
    post = Post(title='Hello')
    comment = Comment()
    comment.fk_author.set()            # chain: comment → person
    post.rfk_comments.set(comment)
    for row in post.ho_select(json_agg={'rfk_comments': ['last_name']}):
        print(row['rfk_comments'])  # [{'last_name': '...'}, ...]

    # Chained FK, forward all the way (A → B → C) — pull fields from an
    # INTERMEDIATE hop too, not just the leaf, via 'intermediate_nodes'.
    # comment → post → person: comment's own 'content' alongside the
    # post's author's 'last_name', merged into one flat object.
    comment = Comment(content='nice post')
    post = Post()
    post.fk_author.set()               # chain: post → person (the leaf)
    comment.fk_post.set(post)
    for row in comment.ho_select(json_agg={
        'fk_post': {
            'fields': ['last_name'],             # leaf (person)
            'intermediate_nodes': {'fields': ['title']},  # hop 1 (post)
        },
    }):
        print(row['fk_post'])  # {'title': '...', 'last_name': '...'}
    ```

    `intermediate_nodes` is purely additive — omit it and a chain behaves
    exactly as before. Field names must be unique across the whole chain
    (a collision raises `RuntimeError`), and it requires an explicit,
    non-empty `fields` list at the leaf.

    *Changed in version 0.18.7* **(breaking)**.

::: half_orm.relation.Relation.ho_count
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

::: half_orm.relation.Relation.ho_is_empty
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

::: half_orm.relation.Relation.ho_update
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

::: half_orm.relation.Relation.ho_delete
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

---

## Async executors

Async counterparts of every executor. Require an async connection opened
with `await model.aconnect()`. Return plain values (not generators) so the
cursor can be closed before returning to the caller.

```python
import asyncio
from half_orm.model import Model

async def main():
    blog = Model('blog')
    await blog.aconnect()
    Author = blog.get_relation_class('blog.author')
    Post = blog.get_relation_class('blog.post')

    alice = await Author(
        name='Alice', email='alice@example.com'
    ).ho_ainsert()

    posts = await Post(author_id=alice['id']).ho_aselect()
    n     = await Post().ho_acount()

    await blog.adisconnect()

asyncio.run(main())
```

::: half_orm.relation.Relation.ho_ainsert
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

*Sync counterpart: [ho_insert](#half_orm.relation.Relation.ho_insert)*

::: half_orm.relation.Relation.ho_aget
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

*Sync counterpart: [ho_get](#half_orm.relation.Relation.ho_get)*

::: half_orm.relation.Relation.ho_aselect
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

*Sync counterpart: [ho_select](#half_orm.relation.Relation.ho_select)*

::: half_orm.relation.Relation.ho_acount
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

*Sync counterpart: [ho_count](#half_orm.relation.Relation.ho_count)*

::: half_orm.relation.Relation.ho_ais_empty
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

*Sync counterpart: [ho_is_empty](#half_orm.relation.Relation.ho_is_empty)*

::: half_orm.relation.Relation.ho_aupdate
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

*Sync counterpart: [ho_update](#half_orm.relation.Relation.ho_update)*

::: half_orm.relation.Relation.ho_adelete
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

*Sync counterpart: [ho_delete](#half_orm.relation.Relation.ho_delete)*

---

## Bulk load

::: half_orm.relation.Relation.ho_copy
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

::: half_orm.relation.Relation.ho_acopy
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

*Sync counterpart: [ho_copy](#half_orm.relation.Relation.ho_copy)*

---

## Introspection

These methods inspect or assert on the predicate **without executing SQL**.

::: half_orm.relation.Relation.ho_assert_is_singleton
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

::: half_orm.relation.Relation.ho_is_set
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

!!! warning "Syntactic check, not semantic — risk of data loss"
    `ho_is_set()` inspects the predicate structure only. When both operands
    of a set operator are constrained, it returns `True` even if the
    extension is semantically equivalent to the full table:

    ```python
    Post() & Post()                             # False — both operands unconstrained
    Post() | Post(title='a')                    # False  — right operand is unconstrained
    Post(title='a') | Post(title=('!=', 'a'))   # True  — but = all posts
    ```

    Because `ho_delete()` and `ho_update()` allow execution without
    `delete_all=True` / `update_all=True` when `ho_is_set()` is `True`,
    these predicates will silently operate on the **entire table**.

    ```python
    # Deletes ALL posts — no error raised
    (Post(title='a') | Post(title=('!=', 'a'))).ho_delete()
    ```

    Always verify the actual extension with `ho_count()` or `ho_mogrify()`
    before destructive operations on set-operator predicates.

!!! note "A write touches the rows the predicate denotes"
    `ho_update()` and `ho_delete()` change exactly the rows `ho_select()`
    returns, whatever the predicate is made of: foreign-key navigation, `&`,
    `|`, `-`. When the predicate joins other tables, the write selects its
    rows with a subquery on the primary key.

    *Changed in version 2.0.1 (and 1.2.2, 0.18.15)*: before, a write through
    `|` or `-` whose operands navigate a foreign key dropped their joins and
    touched other rows; `(a.rfk_posts() | b.rfk_posts()).ho_delete()`
    emptied the table. See the
    [CHANGELOG](https://github.com/half-orm/half-orm/blob/main/CHANGELOG.md).

::: half_orm.relation.Relation.ho_where_display
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

::: half_orm.relation.Relation.ho_structural_key
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

!!! note "Structural, not extensional"
    The key answers *how was this asked*, never *what comes back*. Two
    predicates matching the same rows today keep different keys if they are
    written differently, so a cache keyed this way may miss but can never
    return the wrong rows. Invalidation remains the application's business:
    a `Relation` is a predicate, not a snapshot.

::: half_orm.relation.Relation.ho_read_set
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

!!! note "Invalidation across processes needs a trigger"
    `ho_read_set()` tells an application which cache entries a write
    touches, but only for writes it makes itself. To catch every client,
    have the database say so — a statement-level trigger that calls
    `pg_notify`, and a listener on `notifies()`:

    ```sql
    CREATE FUNCTION public.ho_notify_write() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        PERFORM pg_notify('ho_write', TG_TABLE_SCHEMA || '.' || TG_TABLE_NAME);
        RETURN NULL;
    END $$;

    CREATE TRIGGER ho_notify_write
        AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON blog.post
        FOR EACH STATEMENT EXECUTE FUNCTION public.ho_notify_write();
    ```

    Statement-level, so one notification per statement rather than per row;
    PostgreSQL delivers it at commit and collapses duplicates within a
    transaction. This is DDL, so it belongs in a schema patch, not in
    halfORM.

::: half_orm.relation.Relation.ho_mogrify
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

::: half_orm.relation.Relation.ho_dict
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

::: half_orm.relation.Relation.ho_description
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

---

## Model

::: half_orm.relation.Relation.ho_model
    options:
      show_root_heading: true
      show_source: false
      show_attribute_values: false
      heading_level: 3

---

## Decorators

::: half_orm.relation.singleton
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

::: half_orm.relation.transaction
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3

See also: [Transaction](transaction.md) — the context manager equivalent.

---

## Utilities

::: half_orm.relation.ho_list
    options:
      show_root_heading: true
      show_source: false
      heading_level: 3