#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""Testing utilities for halfORM-based applications.

These helpers work with the dict returned by
:meth:`~half_orm.relation.Relation.ho_where_display` to let you write
**predicate-level tests** — asserting on the structure and values of a
query predicate without executing SQL or inserting test data.

Example::

    from half_orm.testing import leaf_constraints, find_constraints

    result = Post(author_id=1).reviewers().ho_where_display()

    # check that the predicate reaches the author table
    assert any(c['relation'][0] == 'blog.author'
               for c in leaf_constraints(result))

    # check the review-type filter is present
    assert find_constraints(result, field='comment_type', value='review')

The helpers of the second section run against a database: they run a test
in a transaction rolled back at the end (:func:`rollback`,
:func:`arollback`), assert that an operation is refused by one of the
model's constraints (:func:`rejected`, :func:`arejected`), and tell which
constraint refused it (:func:`violated_constraint`).
"""

import contextlib

import psycopg

from half_orm.transaction import AsyncTransaction, Transaction


def leaf_constraints(node):
    """Return all constraints from a :meth:`ho_where_display` tree.

    Since ``ho_where_display`` pre-aggregates constraints at every level,
    this is a direct read of ``node['constraints']`` — no tree traversal needed.

    Args:
        node (dict | None): the value returned by ``ho_where_display()``.

    Returns:
        list[dict]: flat list of constraint dicts, each with keys
        ``relation``, ``field``, ``comp``, ``value``.
    """
    if node is None:
        return []
    return list(node.get('constraints', []))


def constraint_values(node):
    """Return the list of all constraint values in the predicate tree.

    Args:
        node (dict | None): the value returned by ``ho_where_display()``.

    Returns:
        list: all ``value`` entries across every leaf constraint.
    """
    return [c['value'] for c in leaf_constraints(node)]


def constraint_tables(node):
    """Return the set of all ``schema.table`` names present in the predicate tree.

    Args:
        node (dict | None): the value returned by ``ho_where_display()``.

    Returns:
        set[str]: e.g. ``{'blog.post', 'blog.author'}``.
    """
    return {c['relation'][0] for c in leaf_constraints(node)}


def traversed_tables(node):
    """Return the set of *all* ``schema.table`` names reached by the predicate,
    including tables that are only traversed via JOIN without any field constraint.

    Since ``ho_where_display`` pre-aggregates tables at every level,
    this is a direct read of ``node['tables']`` — no tree traversal needed.

    For tables with at least one constraint, use :func:`constraint_tables` instead.

    Args:
        node (dict | None): the value returned by ``ho_where_display()``.

    Returns:
        set[str]: e.g. ``{'blog.post', 'blog.comment', 'actor.person'}``.
    """
    if node is None:
        return set()
    return set(node.get('tables', set()))


def constraint_fields(node):
    """Return the set of all field names constrained in the predicate tree.

    Args:
        node (dict | None): the value returned by ``ho_where_display()``.

    Returns:
        set[str]: e.g. ``{'id', 'comment_type'}``.
    """
    return {c['field'] for c in leaf_constraints(node)}


def find_constraints(node, *, table=None, field=None, comp=None, value=None):
    """Return constraints matching all provided criteria.

    All keyword arguments are optional; only the provided ones are used
    as filters (AND logic).

    Args:
        node (dict | None): the value returned by ``ho_where_display()``.
        table (str | None): ``'schema.table'`` to filter on.
        field (str | None): column name to filter on.
        comp  (str | None): comparator (``'='``, ``'>'``, ``'like'``, …).
        value: Python value to filter on.

    Returns:
        list[dict]: matching constraint dicts.

    Example::

        find_constraints(result, table='blog.comment_type', value='review')
    """
    results = leaf_constraints(node)
    if table is not None:
        results = [c for c in results if c['relation'][0] == table]
    if field is not None:
        results = [c for c in results if c['field'] == field]
    if comp is not None:
        results = [c for c in results if c['comp'] == comp]
    if value is not None:
        results = [c for c in results if c['value'] == value]
    return results


def is_unconstrained(relation):
    """Return ``True`` if *relation* has no constraint at all.

    Equivalent to ``relation.ho_where_display() is None``, but names the
    intent explicitly.

    Args:
        relation: a halfORM relation object.

    Returns:
        bool: ``True`` when the relation is fully unconstrained.

    Example::

        from half_orm.testing import is_unconstrained

        assert is_unconstrained(Person())          # no fields set
        assert not is_unconstrained(Person(id=1))
    """
    return relation.ho_where_display() is None


def assertInvolvesTables(relation, *tables, msg=None):
    """Return ``True`` if *all* given tables appear in the predicate tree,
    or raise :class:`AssertionError` with a diagnostic if any are missing.

    Includes tables that are only traversed via JOIN with no field constraint
    set on them, not just tables that carry a constraint.  To check only
    tables with constraints, use :func:`constraint_tables` directly.

    Args:
        relation: a halfORM relation object.
        *tables (str): one or more ``'schema.table'`` strings that must all
            be present.
        msg (str | None): custom message, overrides the generated diagnostic.

    Returns:
        bool: ``True`` when every table in *tables* is reached.

    Raises:
        AssertionError: with a list of missing tables and found tables when
            at least one expected table is absent.

    Example::

        from half_orm.testing import assertInvolvesTables

        assertInvolvesTables(
            Post(title='Hello').commenters(),
            'blog.post', 'blog.comment', 'actor.person',
        )
    """
    found = traversed_tables(relation.ho_where_display())
    missing = set(tables) - found
    if missing:
        raise AssertionError(
            msg or (
                f"missing tables: {sorted(missing)}\n"
                f"Found: {sorted(found)}"
            )
        )
    return True


def assertTablePath(relation, *tables, msg=None):
    """Assert that the FK traversal path of *relation* matches *tables* exactly.

    The path lists tables in **navigation order** (the order you traverse
    foreign keys to reach the result), which may differ from the SQL JOIN
    order.  A table that is visited more than once (e.g. a self-referential
    path) appears multiple times.

    Unlike :func:`assertInvolvesTables` (which is order- and duplicate-free),
    this function checks the *exact* ordered sequence including repetitions.

    Only works on simple (non-compound) predicates; raises
    :class:`AssertionError` if the relation uses ``|``, ``&``, or ``-``.

    Args:
        relation: a halfORM relation object.
        *tables (str): expected ``'schema.table'`` sequence, in traversal order.
        msg (str | None): custom message, overrides the generated diagnostic.

    Raises:
        AssertionError: when the path differs from *tables*, or the predicate
            is compound / unconstrained.

    Example::

        from half_orm.testing import assertTablePath

        assertTablePath(
            Post(title='Hello').commenters(),
            'blog.post', 'blog.comment', 'actor.person',
        )
    """
    node = relation.ho_where_display()
    if node is None:
        raise AssertionError(msg or "relation is unconstrained — no table path")
    if 'operator' in node:
        raise AssertionError(
            msg or "assertTablePath requires a simple (non-compound) predicate"
        )
    path = node.get('table_path', [])
    expected = list(tables)
    if path != expected:
        raise AssertionError(
            msg or (
                f"table path differs:\n"
                f"  expected: {expected}\n"
                f"  found:    {path}"
            )
        )
    return True


def constraint_count(relation, *, table=None, field=None, comp=None, value=None):
    """Return the number of constraints in *relation*'s predicate that match
    all provided criteria.

    All keyword arguments are optional; only the provided ones are used as
    filters (AND logic).  With no criteria, returns the total number of leaf
    constraints.

    Args:
        relation: a halfORM relation object.
        table (str | None): ``'schema.table'`` to filter on.
        field (str | None): column name to filter on.
        comp  (str | None): comparator (``'='``, ``'>'``, ``'like'``, …).
        value: Python value to filter on.

    Returns:
        int: number of matching constraints.

    Example::

        from half_orm.testing import constraint_count

        # exactly one constraint on actor.person
        assert constraint_count(Person(last_name='Martin').posts(),
                                table='actor.person') == 1
    """
    return len(find_constraints(
        relation.ho_where_display(),
        table=table, field=field, comp=comp, value=value,
    ))


def assertConstraintsMatch(relation, *, table=None, field=None, comp='=', value=None, msg=None):
    """Assert that at least one constraint in *relation*'s predicate matches
    all provided criteria.

    Raises :class:`AssertionError` with a diagnostic listing every leaf
    constraint that was actually found when no match exists — much more useful
    than the bare ``AssertionError: False`` produced by
    ``assertTrue(constraints_match(...))``.

    Args:
        relation: a halfORM relation object.
        table (str | None): ``'schema.table'`` to match.
        field (str | None): column name to match.
        comp  (str | None): comparator (``'='``, ``'>'``, ``'like'``, …).
        value: Python value to match.
        msg   (str | None): custom message, overrides the generated one.

    Raises:
        AssertionError: when no constraint satisfies all criteria.

    Example::

        from half_orm.testing import assertConstraintsMatch

        assertConstraintsMatch(
            Person(last_name='Martin').posts(),
            table='actor.person', field='last_name', value='Martin',
        )
    """
    node = relation.ho_where_display()
    matched = find_constraints(node, table=table, field=field, comp=comp, value=value)
    if not matched:
        criteria = {k: v for k, v in [
            ('table', table), ('field', field), ('comp', comp), ('value', value),
        ] if v is not None}
        found = leaf_constraints(node)
        raise AssertionError(
            msg or f"no constraint matched {criteria}\nFound: {found}"
        )


def assertSamePredicate(rel1, rel2, msg=None):
    """Assert that two relations produce the same logical predicate.

    Compares the relations' structural keys
    (:meth:`~half_orm.relation.Relation.ho_structural_key`), ignoring relation
    aliases (``r{ho_id}``) which differ between object instances even for
    equivalent queries. Commutative operators (``or``, ``and``) are normalised
    so that ``A | B`` and ``B | A`` are considered equal; ``and not`` is not
    commutative and is compared as-is. Relations on different tables never
    match, including when both are unconstrained.

    *Changed in version 1.2.0: two unconstrained relations on different tables
    used to compare equal, because both yielded an empty predicate, and a
    predicate compared equal to its complement. The relation and the negation
    are now part of the comparison.*

    Args:
        rel1: first halfORM relation object.
        rel2: second halfORM relation object.
        msg (str | None): custom message, overrides the generated diagnostic.

    Raises:
        AssertionError: when the two predicates differ structurally.

    Example::

        from half_orm.testing import assertSamePredicate

        assertSamePredicate(
            post.reviewers(),
            post.rfk_comments().fk_author(),
        )
    """
    k1 = rel1.ho_structural_key()
    k2 = rel2.ho_structural_key()
    if k1 != k2:
        raise AssertionError(
            msg or f"predicates differ:\n  left:  {k1}\n  right: {k2}"
        )


def constraints_match(relation, *, table=None, field=None, comp='=', value=None):
    """Return ``True`` if at least one constraint in *relation*'s predicate
    matches all provided criteria.

    Takes a :class:`~half_orm.relation.Relation` object directly — calls
    :meth:`~half_orm.relation.Relation.ho_where_display` internally.

    Args:
        relation: a halfORM relation object.
        table (str | None): ``'schema.table'`` to match.
        field (str | None): column name to match.
        comp  (str | None): comparator (``'='``, ``'>'``, ``'like'``, …).
        value: Python value to match.

    Returns:
        bool: ``True`` if at least one constraint satisfies all criteria.

    Example::

        from half_orm.testing import constraints_match

        posts = Person(last_name='Martin').posts()
        assert constraints_match(posts, table='actor.person',
                                 field='last_name', comp='=', value='Martin')
    """
    return bool(find_constraints(
        relation.ho_where_display(),
        table=table, field=field, comp=comp, value=value,
    ))

# ---------------------------------------------------------------------------
# With a database: the model's constraints
# ---------------------------------------------------------------------------

#: The kind of constraint behind each SQLSTATE of an integrity violation.
CONSTRAINT_KINDS = {
    '23505': 'unique',
    '23503': 'foreign_key',
    '23502': 'not_null',
    '23514': 'check',
    '23P01': 'exclusion',
}


def violated_constraint(exc):
    """Return ``(kind, name)`` for the constraint that rejected an operation.

    *kind* is one of ``'unique'``, ``'foreign_key'``, ``'not_null'``,
    ``'check'``, ``'exclusion'`` (read from the SQLSTATE), ``None`` for
    another integrity violation; *name* is the name of the constraint
    (``exc.diag.constraint_name``). PostgreSQL does not name the constraint
    of a ``NOT NULL`` violation: *name* is then ``None``, and the column is
    in ``exc.diag.column_name``.

    Meant for business code that translates a refusal of the database as
    well as for tests: the model guarantees the rule, the code only says
    what the refusal means.

    Args:
        exc (BaseException): any exception.

    Returns:
        tuple[str | None, str | None] | None: ``None`` when *exc* is not a
        :class:`psycopg.IntegrityError`.

    Example::

        from half_orm.testing import violated_constraint

        try:
            Author(name=name, email=email).ho_insert()
        except psycopg.IntegrityError as exc:
            if violated_constraint(exc) == ('unique', 'author_email_key'):
                raise EmailAlreadyUsed(email) from exc
            raise

    *New in version 2.3.0.*
    """
    if not isinstance(exc, psycopg.IntegrityError):
        return None
    return CONSTRAINT_KINDS.get(exc.sqlstate), exc.diag.constraint_name


class _NotRejected(Exception):
    "Raised inside the transaction of a block that went through, to undo it."


def _expected(constraint, kind, column):
    "Check the arguments of rejected(); return them as a readable criteria."
    if constraint is None and kind is None and column is None:
        raise ValueError("rejected() needs constraint, kind or column")
    if kind is not None and kind not in CONSTRAINT_KINDS.values():
        raise ValueError(
            f"kind must be one of {sorted(CONSTRAINT_KINDS.values())}, got {kind!r}")
    return ', '.join(
        f'{key}={value!r}' for key, value in
        (('constraint', constraint), ('kind', kind), ('column', column))
        if value is not None)


def _check_refusal(exc, constraint, kind, column, expected):
    "Raise AssertionError if `exc` is not the refusal that was expected."
    found_kind, found_name = violated_constraint(exc)
    found_column = exc.diag.column_name
    if ((constraint is None or found_name == constraint)
            and (kind is None or found_kind == kind)
            and (column is None or found_column == column)):
        return
    details = ', '.join(
        str(item) for item in
        (found_kind or exc.sqlstate,
         found_column and f'column {found_column}')
        if item)
    raise AssertionError(
        f"rejected by {found_name or 'an unnamed constraint'} ({details}), "
        f"expected {expected}") from exc


@contextlib.contextmanager
def rejected(model, *, constraint=None, kind=None, column=None):
    """Assert that the block is rejected by a constraint of the database.

    The block runs in a transaction of *model* that is always undone: a
    savepoint when a transaction is open, which stays usable after the
    refusal, and otherwise a transaction rolled back. Constraints declared
    ``DEFERRABLE INITIALLY DEFERRED``, normally checked at the COMMIT, are
    checked at the end of the block (``SET CONSTRAINTS ALL IMMEDIATE``,
    undone with the block); a deferred violation left by the enclosing
    transaction before the block is then reported too.

    At least one criterion is required; all those given must match.

    Args:
        model (Model): the model whose connection the block uses.
        constraint (str | None): name of the constraint expected to reject
            the block (``exc.diag.constraint_name``).
        kind (str | None): ``'unique'``, ``'foreign_key'``, ``'not_null'``,
            ``'check'`` or ``'exclusion'``.
        column (str | None): column named by the refusal
            (``exc.diag.column_name``). PostgreSQL does not name ``NOT NULL``
            constraints: ``kind='not_null', column=...`` says which one.

    Raises:
        AssertionError: when the block goes through, or is rejected by
            another constraint.
        ValueError: when no criterion is given, or *kind* is unknown.

    Any other exception raised by the block, including a database error
    that is not an integrity violation, propagates unchanged.

    Example::

        from half_orm.testing import rejected

        with rejected(blog, constraint='author_email_key'):
            Author(name='Bob', email='alice@example.com').ho_insert()

        with rejected(blog, kind='not_null', column='title'):
            Post(content='no title').ho_insert()

    *New in version 2.3.0.*
    """
    expected = _expected(constraint, kind, column)
    try:
        with Transaction(model):
            yield
            # Within the savepoint: rolling it back restores the deferred mode.
            model._execute_query('SET CONSTRAINTS ALL IMMEDIATE')  # pylint: disable=protected-access
            raise _NotRejected
    except _NotRejected:
        pass
    except psycopg.IntegrityError as exc:
        _check_refusal(exc, constraint, kind, column, expected)
        return
    raise AssertionError(f"not rejected, expected {expected}")


@contextlib.asynccontextmanager
async def arejected(model, *, constraint=None, kind=None, column=None):
    """Async counterpart of :func:`rejected`, on the async connection.

    The block runs in an :class:`~half_orm.transaction.AsyncTransaction` of
    *model*, always undone, with the same criteria and the same failures.

    Example::

        from half_orm.testing import arejected

        async with arejected(blog, kind='foreign_key'):
            await Post(title='Hi', author_id=unknown_id).ho_ainsert()

    *New in version 2.3.0.*
    """
    expected = _expected(constraint, kind, column)
    try:
        async with AsyncTransaction(model):
            yield
            await model._aexecute_query('SET CONSTRAINTS ALL IMMEDIATE')  # pylint: disable=protected-access
            raise _NotRejected
    except _NotRejected:
        pass
    except psycopg.IntegrityError as exc:
        _check_refusal(exc, constraint, kind, column, expected)
        return
    raise AssertionError(f"not rejected, expected {expected}")


class RolledBack:
    """What :func:`rollback` and :func:`arollback` yield.

    Attributes:
        after_commit (list): the ``after_commit`` callbacks registered so far
            in the transaction, in registration order; after the block,
            those it ended with. None of them runs, nothing being committed:
            a test checks here that one would have run, and may call it.
    """

    def __init__(self, transaction):
        self.__transaction = transaction
        self.__final = None

    @property
    def after_commit(self):
        if self.__final is not None:
            return list(self.__final)
        return self.__transaction._pending_after_commit()  # pylint: disable=protected-access

    def _close(self):
        "Keep the pending callbacks: the transaction drops them on exit."
        self.__final = self.after_commit


def _outermost(transaction, name):
    "Refuse to open `name` inside a transaction it could not roll back."
    if transaction.is_set():
        raise RuntimeError(
            f"{name}() must open the outermost transaction: one is already open")


@contextlib.contextmanager
def rollback(model):
    """Run the block in a transaction of *model* rolled back at the end.

    For tests that write: whatever the block does in the database is undone,
    whether it ends normally or with an exception, which propagates. The
    transactions of the code under test become savepoints of this one: an
    exception still rolls back to the savepoint, as it would roll back the
    transaction, but their COMMIT commits nothing, so a test cannot see the
    rows from another connection.

    ``after_commit`` callbacks never run, nothing being committed: they are
    listed in the ``after_commit`` attribute of the yielded object.
    ``after_rollback`` callbacks run at the end, as for any rollback.

    Isolation holds for everything that goes through the model's connection
    in this thread. Code that calls ``commit()`` on the connection itself,
    or that works from another thread, escapes it.

    Args:
        model (Model): the model whose connection the block uses.

    Yields:
        RolledBack: lists the pending ``after_commit`` callbacks.

    Raises:
        RuntimeError: when a transaction of *model* is already open in this
            thread: it would be the one to decide, and could commit.

    Example::

        from half_orm.testing import rollback

        def test_publish():
            with rollback(blog) as tx:
                post = Author(name='Alice').publish('Hello')
                assert len(tx.after_commit) == 1
            # whatever publish() wrote is gone

    A pytest fixture (half_orm does not depend on pytest)::

        @pytest.fixture
        def db():
            with rollback(blog):
                yield blog

    *New in version 2.3.0.*
    """
    transaction = Transaction(model)
    _outermost(transaction, 'rollback')
    with transaction:
        transaction._rollback_on_exit()  # pylint: disable=protected-access
        rolled_back = RolledBack(transaction)
        try:
            yield rolled_back
        finally:
            rolled_back._close()  # pylint: disable=protected-access


@contextlib.asynccontextmanager
async def arollback(model):
    """Async counterpart of :func:`rollback`, on the async connection.

    A model has one async connection, which every ``ho_a*`` call uses: the
    code under test, including tasks it runs concurrently on the same
    model, works inside this transaction.

    Example::

        from half_orm.testing import arollback

        async def test_publish():
            async with arollback(blog) as tx:
                await Author(name='Alice').apublish('Hello')

    *New in version 2.3.0.*
    """
    transaction = AsyncTransaction(model)
    _outermost(transaction, 'arollback')
    async with transaction:
        transaction._rollback_on_exit()  # pylint: disable=protected-access
        rolled_back = RolledBack(transaction)
        try:
            yield rolled_back
        finally:
            rolled_back._close()  # pylint: disable=protected-access
