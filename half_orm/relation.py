#-*- coding: utf-8 -*-
# pylint: disable=protected-access, too-few-public-methods, no-member

"""Core predicate/relation abstraction for halfORM.

A :class:`Relation` object is a **predicate** — it describes the logical
condition that rows must satisfy to belong to the relation. Its *extension*
is the set of rows currently satisfying that predicate in the database.

This module is used by :mod:`half_orm.model` to generate relation classes
via :meth:`~half_orm.model.Model.get_relation_class`. It also provides the
:func:`singleton` and :func:`transaction` decorators for use in custom
subclasses.

Example:
    >>> from half_orm.model import Model
    >>> blog = Model('blog')
    >>> Author = blog.get_relation_class('blog.author')
    >>> Author(last_name='Martin').ho_count()   # cardinality of the predicate
    3
"""

import csv
import inspect
import itertools
import logging
from dataclasses import dataclass
import re
import operator
from functools import wraps, reduce
from collections import OrderedDict
from typing import List, Generic, TypeVar, Dict, Optional
from keyword import iskeyword
import psycopg
from psycopg.rows import dict_row
from half_orm import relation_errors
from half_orm.transaction import Transaction, AsyncTransaction
from half_orm.field import Field
from half_orm import model_errors
from half_orm import naming
from half_orm._predicate import canonical_predicate
from half_orm import utils
from half_orm.sql_ast import (
    Select as ASTSelect, Insert as ASTInsert, Update as ASTUpdate,
    Delete as ASTDelete, Join as ASTJoin, Raw as ASTRaw,
    Returning as ASTReturning,
    And as ASTAnd, Not as ASTNot, Group as ASTGroup, SetOp as ASTSetOp,
    CompoundSelect as ASTCompoundSelect,
)

_LOGGER = logging.getLogger(__name__)

def _ho_walk_fk_chain(fk_rel):
    """Walk `fk_rel`'s forward chain of already-`.set()` FKeys (`_ho_join_to`),
    one single (non-branching) hop at a time.

    Returns ``(hops, chain_has_list)`` where ``hops`` is an ordered list of
    ``(chained_fkey, chained_rel)`` for every relation strictly *after*
    `fk_rel` in the chain (empty if nothing further was `.set()`), and
    ``chain_has_list`` is True iff any of those further hops is a
    non-singleton reverse FKey (i.e. the aggregation must produce a JSON
    array, not a scalar, for at least that hop).

    Raises ``RuntimeError`` if a relation in the chain has more than one
    FKey `.set()` simultaneously — branching FK chains are not supported by
    ``json_agg`` (which relation would you land on?).

    Shared by both the LEFT JOIN and the ``distinct`` correlated-subquery
    paths of ``_ho_prep_json_agg_select`` so the chain-walking/branching
    rules never drift apart between them.
    """
    hops = []
    chain_has_list = False
    current_rel = fk_rel
    while current_rel._ho_join_to:
        if len(current_rel._ho_join_to) > 1:
            raise RuntimeError(
                f"json_agg: branching FK chains are not supported — "
                f"{current_rel._qrn} has {len(current_rel._ho_join_to)} FKs set simultaneously.")
        chained_fkey, chained_rel = next(iter(current_rel._ho_join_to.items()))
        chained_rel._ho_query_type = 'select'
        if chained_fkey.is_reverse and not chained_fkey.is_singleton:
            chain_has_list = True
        hops.append((chained_fkey, chained_rel))
        current_rel = chained_rel
    return hops, chain_has_list


def _ho_copy_columns(obj, data, columns, method):
    """Resolve and check the column list a COPY statement will name.

    No parameter can stand for an identifier, so these names are interpolated
    into the statement -- and they arrive from a CSV header or from the keys of
    the caller's dicts, both of which are routinely deserialised from outside
    the program. Only a name the relation actually has may pass.

    Consumes the header line when *data* is a file-like object and *columns*
    is None, leaving the stream positioned on the first row.
    """
    if columns is None:
        if hasattr(data, 'read'):
            header = data.readline()
            if not header:
                raise ValueError(f'{method}: empty input, no header row')
            # PostgreSQL parses the body as CSV, so the header is read the
            # same way: splitting on ',' mangles any quoted name holding one.
            columns = next(csv.reader([header]), [])
        else:
            if not data:
                raise ValueError(f'{method}: data must not be empty')
            columns = list(data[0].keys())

    columns = [column.strip() if isinstance(column, str) else column
               for column in columns]
    if not columns:
        raise ValueError(f'{method}: no columns to copy')

    unknown = [column for column in columns if column not in obj._ho_fields]
    if unknown:
        raise relation_errors.UnknownAttributeError(
            ', '.join(str(column) for column in unknown))
    return columns


# Relation aliases. itertools.count is atomic in CPython, so concurrent
# relations cannot be handed the same number.
_ho_alias_counter = itertools.count(1)


def _ho_unquote_ident(name):
    """Undo _ho_quote_ident; a bare name is returned unchanged.

    Column names arrive pre-quoted from the foreign-key machinery, which keeps
    them ready for interpolation into a join condition and hands the same list
    to ``ho_select``. Only a fully quoted name is unwrapped -- ``first_name"``
    is not one, and stays as it is so the membership test can refuse it.
    """
    if len(name) >= 2 and name.startswith('"') and name.endswith('"'):
        return name[1:-1].replace('""', '"')
    return name


def _ho_quote_ident(name):
    """Quote `name` as a PostgreSQL identifier, doubling any embedded quote.

    Column names come from the catalog and alias names from the caller;
    neither is interpolated raw into the query, so a name carrying a ``"``
    can never close the identifier and open SQL of its own.
    """
    return '"' + str(name).replace('"', '""') + '"'


def _ho_quote_literal(value):
    "Quote `value` as a single-quoted SQL string literal."
    return "'" + str(value).replace("'", "''") + "'"


# One ORDER BY term: a column (bare or double-quoted) or an output-column
# ordinal, optionally followed by a direction and a NULLS placement. Anything
# else — an expression, a function call, a qualified name, a second statement —
# is refused, because `order_by` is interpolated into the query rather than
# bound as a parameter.
_ORDER_BY_TERM_RE = re.compile(
    r'''\s*
        (?: "(?P<quoted>(?:[^"]|"")+)"      # "quoted column"
          | (?P<bare>[A-Za-z_][A-Za-z0-9_$]*)   # bare_column
          | (?P<ordinal>[1-9][0-9]*)            # output column number
        )
        (?:\s+(?P<direction>asc|desc))?
        (?:\s+nulls\s+(?P<nulls>first|last))?
        \s*''',
    re.IGNORECASE | re.VERBOSE)


def _ho_parse_order_by(order_by, columns, context='order_by', render=None):
    """Render `order_by` as a safe SQL ORDER BY clause.

    Accepts the documented forms — ``'name'``, ``'name desc'``,
    ``'last_name, first_name desc'``, ``'name desc nulls last'``, and
    output-column ordinals — checking every column name against `columns`
    and quoting it on the way out.

    An expression (``lower(name)``), a qualified name (``r1.name``) or
    anything carrying a quote or a semicolon is refused: use
    :meth:`~half_orm.model.Model.execute_query` when a query genuinely needs
    arbitrary SQL there.

    Args:
        order_by (str): the clause to parse.
        columns (Iterable[str]): the column names accepted in this context.
        context (str): parameter name to quote in error messages.
        render (Callable[[str], str] | None): turns an accepted name into
            SQL. By default the name is quoted as it is, which is only right
            when the Python name of a column is its SQL name.

    Returns:
        str: the rendered clause, e.g. ``'"last_name" asc, "id" desc'``.

    Raises:
        ValueError: if `order_by` is not a string or does not parse.
        UnknownAttributeError: if a term names a column the relation has not.
    """
    if not isinstance(order_by, str):
        raise ValueError(
            f"{context} must be a string, got {type(order_by).__name__!r}")

    rendered = []
    pos = 0
    while True:
        match = _ORDER_BY_TERM_RE.match(order_by, pos)
        if not match or match.end() == pos:
            raise ValueError(
                f"Invalid {context}: {order_by!r}. Expected a comma-separated list of "
                f"'<column> [asc|desc] [nulls first|last]'.")
        quoted, bare, ordinal = match.group('quoted', 'bare', 'ordinal')
        if ordinal is not None:
            term = ordinal
        else:
            name = quoted.replace('""', '"') if quoted is not None else bare
            if name not in columns:
                raise relation_errors.UnknownAttributeError(f"{name} ({context})")
            term = render(name) if render else _ho_quote_ident(name)
        if match.group('direction'):
            term += f" {match.group('direction').lower()}"
        if match.group('nulls'):
            term += f" nulls {match.group('nulls').lower()}"
        rendered.append(term)

        pos = match.end()
        if pos == len(order_by):
            break
        if order_by[pos] != ',':
            raise ValueError(
                f"Invalid {context}: {order_by!r}. Unexpected "
                f"{order_by[pos]!r} at position {pos}.")
        pos += 1
    return ', '.join(rendered)


def _ho_check_json_agg_field(rel, name, fkey_attr):
    """Check that `name` is a column of `rel`, as ``ho_select(*args)`` does
    for its own projection list.

    ``json_agg`` reaches the SQL through a different path than
    ``_ho_check_colums``, so without this a caller-supplied field name would
    land in the query unchecked.

    Raises:
        UnknownAttributeError: if `name` is not a column of `rel`.
    """
    if not isinstance(name, str):
        raise relation_errors.UnknownAttributeError(
            f"json_agg['{fkey_attr}']: field names must be strings, got "
            f"{type(name).__name__}")
    if name not in rel._ho_fields:
        raise relation_errors.UnknownAttributeError(
            f"{name} (json_agg['{fkey_attr}'] on {rel._qrn})")
    return name


def _ho_build_json_agg_pairs(fk_rel, hops, spec, fields, fkey_attr):
    """Collect the ordered ``(field_name, rel)`` pairs to project into a
    single ``json_build_object`` for one `json_agg` entry — the leaf's own
    `fields` (last hop, or `fk_rel` itself if `hops` is empty) PLUS, when
    the spec carries an ``intermediate_nodes`` fragment, each intermediate
    hop's own fields (see `_ho_prep_json_agg_select`'s docstring for the
    spec shape: `fields` always means "the leaf", `intermediate_nodes` is
    everything strictly before it — asymmetric on purpose, so a bare
    `{'fields': [...]}` spec keeps meaning exactly what it means today even
    once a chain is present; see test_chained_fk_returns_list_of_leaf).

    Raises `RuntimeError` on a field-name collision across hops, or if
    `intermediate_nodes` nests deeper than the actual `.set()` chain.
    """
    chain = [fk_rel] + [rel for _, rel in hops]
    leaf_rel = chain[-1]
    intermediate_rels = chain[:-1]

    pairs = []
    seen = set()
    current_spec = spec.get('intermediate_nodes') if isinstance(spec, dict) else None
    for rel in intermediate_rels:
        if current_spec is None:
            continue
        for f in current_spec.get('fields', []):
            _ho_check_json_agg_field(rel, f, fkey_attr)
            if f in seen:
                raise RuntimeError(
                    f"json_agg: field '{f}' is requested by more than one node in the "
                    f"same FK chain — use distinct column names across hops.")
            seen.add(f)
            pairs.append((f, rel))
        current_spec = current_spec.get('intermediate_nodes')
    if current_spec is not None:
        raise RuntimeError(
            "json_agg: 'intermediate_nodes' nests deeper than the actual FK chain — "
            f"no further FK is .set() past {leaf_rel._qrn}.")
    for f in fields:
        _ho_check_json_agg_field(leaf_rel, f, fkey_attr)
        if f in seen:
            raise RuntimeError(
                f"json_agg: field '{f}' is requested by more than one node in the "
                f"same FK chain — use distinct column names across hops.")
        seen.add(f)
        pairs.append((f, leaf_rel))
    return pairs


class _ModelOfRelation:
    """Descriptor of ``Relation.ho_model``: the class's model, read-only.

    A property is read on instances only; this one is read on the class too
    (``Post.ho_model``), and refuses an assignment on an instance.
    """
    def __get__(self, obj, cls=None):
        if cls is None:
            cls = type(obj)
        return cls._ho_model

    def __set__(self, obj, value):
        raise AttributeError("ho_model is read-only")


class _SetOperators:
    """_SetOperators class stores the set operations made on the Relation class objects

    - __operator is one of {'or', 'and', 'sub', 'neg'}
    - __right is a Relation object. It can be None if the operator is 'neg'.
    """
    def __init__(self, left, operator=None, right=None):
        self.__left = left
        self.__operator = operator
        self.__right = right

    @property
    def operator(self):
        """Property returning the __operator value."""
        return self.__operator
    @operator.setter
    def operator(self, operator):
        """Set operator setter."""
        self.__operator = operator

    @property
    def left(self):
        """Returns the left object of the set operation."""
        return self.__left
    @left.setter
    def left(self, left):
        """left operand (relation) setter."""
        self.__left = left

    @property
    def right(self):
        """Property returning the right operand (relation)."""
        return self.__right
    @right.setter
    def right(self, right):
        """right operand setter."""
        self.__right = right

class Relation:
    """Used as a base class for the classes generated by
    `Model.get_relation_class <#half_orm.model.Model.get_relation_class>`_.

    Args:
        **kwargs: the arguments names must correspond to the columns names of the relation.

    Raises:
        UnknownAttributeError: If the name of an argument doesn't match a column name in the
            relation considered.

    Examples:
        You can generate a class for any relation in your database:
            >>> from half_orm.model import Model
            >>> model = Model('halftest')
            >>> class Person(model.get_relation_class('actor.person')):
            >>>     # your code

        To define a set of data in your relation at instantiation:
            >>> gaston = Person(last_name='Lagaffe', first_name='Gaston')
            >>> all_names_starting_with_la = Person(last_name=('ilike', 'la%'))

        Or to constrain an instantiated object via its\
            `Fields <#half_orm.field.Field>`_:
            >>> person = Person()
            >>> person.birth_date = ('>', '1970-01-01')

        Raises an `UnknownAttributeError <#half_orm.relation_errors.UnknownAttributeError>`_:
            >>> Person(lost_name='Lagaffe')
            [...]UnknownAttributeError: ERROR! Unknown attribute: {'lost_name'}.
    """
    _ho_fields_aliases = {}
    _rels_ids = {}

    def __init__(self, **kwargs):
        _fqrn = ""
        """The names of the arguments must correspond to the names of the columns in the relation.
        """
        module = __import__(self.__module__, globals(), locals(), ['FKEYS_PROPERTIES', 'FKEYS'], 0)
        self._ho_fields = {}
        self._ho_fields_by_fieldnum = {}
        self._ho_pkey = {}
        self._ho_ukeys = []
        self._ho_fkeys = OrderedDict()
        self._ho_fkeys_attr = set()
        self._ho_join_to = {}
        self._ho_union_branches = None   # set by __or__ when FK joins require UNION
        self._ho_except_branches = None  # set by __sub__ when FK joins require EXCEPT
        self._ho_is_singleton = False
        self._ho_only = False
        self._ho_neg = False
        self._ho_set_fields()
        self._ho_set_fkeys()
        self._ho_query = ""
        self._ho_query_type = None
        self._ho_ast_joins = []
        self._ho_set_operators = _SetOperators(self)

        self._ho_id_cast = None
        self._ho_alias_id = next(_ho_alias_counter)
        self._ho_mogrify = False
        self._ho_check_colums(*kwargs.keys())
        _ = {self.__dict__[field_name].set(value)
            for field_name, value in kwargs.items() if value is not None}
        self._ho_isfrozen = True

    def __call__(self, **kwargs):
        return self.__class__(**kwargs)

    def _ho_check_colums(self, *args):
        """Check that the args are actual columns of the relation.

        Matched exactly. Quotes used to be deleted from a name before
        comparing it, so ``first_name"`` passed as ``first_name`` and reached
        the query carrying its quote; and since the report was built from the
        stripped set, the offending name was missing from the message --
        ``Unknown attribute: .`` A non-string used to raise AttributeError
        from inside the check rather than naming the problem.

        A fully quoted name is unwrapped first: the foreign-key machinery
        stores its column names that way and hands them straight to
        ``ho_select``.
        """
        unknown = [arg for arg in args
                   if not isinstance(arg, str)
                   or _ho_unquote_ident(arg) not in self._ho_fields]
        if unknown:
            raise relation_errors.UnknownAttributeError(', '.join(
                arg if isinstance(arg, str) else repr(arg) for arg in unknown))

    def _ho_column_sql(self, name, labelled=False):
        """Render one column of this relation as SQL.

        ``_ho_fields`` is keyed by the *Python* name, which is not always the
        column's own: ``a = 1`` is a legitimate column name in PostgreSQL but
        cannot be an attribute, so it is exposed as ``columnN``. WHERE and
        INSERT already resolve through ``Field.name``; the projection list and
        RETURNING did not, and asked PostgreSQL for a column called
        ``column5``, which no table has.

        With `labelled`, a renamed column is also labelled back, so a caller
        who asked for ``column5`` reads ``row['column5']`` rather than having
        to know the name that could not be an attribute in the first place.
        """
        if name == '*':
            return self._ho_star_sql()
        py_name = _ho_unquote_ident(name) if isinstance(name, str) else name
        field = self._ho_fields.get(py_name)
        if field is None:
            raise relation_errors.UnknownAttributeError(str(name))
        sql = _ho_quote_ident(field.name)
        if labelled and field.name != py_name:
            sql = f'{sql} as {_ho_quote_ident(py_name)}'
        return sql

    def _ho_field_by_column(self, column):
        """The Field of the column called `column` in the database, or None.

        Foreign keys name their columns as the database does, and a column
        may be known in Python under another name. Quoted names, as the
        foreign-key machinery stores them, are unwrapped first.
        """
        column = _ho_unquote_ident(column)
        return next((field for field in self._ho_fields.values()
                     if field.name == column), None)

    def _ho_py_names(self, columns):
        """The Python names of `columns`, given as the database names them.

        Raises:
            UnknownAttributeError: if one of them is not a column of the
                relation.
        """
        names = []
        by_field = {id(field): py_name for py_name, field in self._ho_fields.items()}
        for column in columns:
            field = self._ho_field_by_column(column)
            if field is None:
                raise relation_errors.UnknownAttributeError(str(column))
            names.append(by_field[id(field)])
        return names

    def _ho_star_sql(self, prefix=''):
        """Every column of the relation, each under its Python name.

        ``<prefix>*`` when every column is called in Python what it is called
        in the database, which keeps the statements of an ordinary relation
        exactly as they were. Otherwise the columns are listed, and the ones
        known under another name are labelled with it: a row comes back keyed
        the way the relation is, so that it can be passed back to a
        constructor -- ``*`` returned ``a = 1`` for the column the relation
        calls ``column2``.
        """
        if all(field.name == py_name for py_name, field in self._ho_fields.items()):
            return f'{prefix}*'
        return ', '.join(
            f'{prefix}{_ho_quote_ident(field.name)}'
            + ('' if field.name == py_name else f' as {_ho_quote_ident(py_name)}')
            for py_name, field in self._ho_fields.items())

    def _ho_row_json_sql(self, binary=False):
        """A JSON object of the whole row, keyed by Python names.

        ``row_to_json``/``to_jsonb`` key the object by the SQL names, so a
        renamed column is taken out and put back under its Python name. That
        is done on ``jsonb`` -- ``json`` has no operator to remove a key --
        and in slices: ``jsonb_build_object`` takes at most 100 arguments.
        """
        rel_id = f'r{self.ho_id}'
        renamed = [(py_name, field.name) for py_name, field in self._ho_fields.items()
                   if field.name != py_name]
        if not renamed:
            return f'to_jsonb({rel_id})' if binary else f'row_to_json({rel_id})'
        expr = f'to_jsonb({rel_id})' + ''.join(
            f' - {_ho_quote_literal(column)}' for _, column in renamed)
        for start in range(0, len(renamed), 50):
            pairs = ', '.join(
                f'{_ho_quote_literal(py_name)}, {rel_id}.{_ho_quote_ident(column)}'
                for py_name, column in renamed[start:start + 50])
            expr = f'({expr}) || jsonb_build_object({pairs})'
        return expr

    #@utils.trace
    _HO_WRITABLE_KINDS = {'Table', 'Partioned table'}

    def _ho_check_writable(self):
        """Raise ReadOnlyRelationError if the relation does not support writes."""
        if self._ho_kind not in self._HO_WRITABLE_KINDS:
            from half_orm.relation_errors import ReadOnlyRelationError
            raise ReadOnlyRelationError(self)

    def _ho_prep_insert(self, *args, upsert=False):
        """Prepare an INSERT query. Returns (query, vals)."""
        self._ho_check_writable()
        _ = args and args != ('*',) and self._ho_check_colums(*args)
        self._ho_query_type = 'insert'
        fields_names, values, fk_fields, fk_query, fk_values = self.__what()
        placeholders = ["%s" for _ in range(len(values))]
        if fk_fields:
            fields_names += fk_fields
            placeholders += fk_query
            values += fk_values
        returning = args or ['*']
        pk_cols = ([_ho_quote_ident(field.name) for field in self._ho_pkey.values()]
                   if upsert else None)
        stmt = ASTInsert(
            table=self._qrn,
            columns=fields_names,
            placeholders=placeholders,
            values=values,
            upsert=upsert,
            pk_columns=pk_cols,
            returning=ASTReturning(
                [self._ho_column_sql(col, labelled=True) for col in returning]),
        )
        query, vals = stmt.to_sql()
        return query, tuple(vals)

    def ho_insert(self, *args, upsert:Optional[bool]=False) -> 'dict':
        """Insert the row described by this predicate. *Executes SQL.*

        Args:
            *args: column names to include in the returned dict. If omitted,
                all columns are returned (equivalent to ``RETURNING *``).
            upsert (bool): add ``ON CONFLICT DO UPDATE`` to the INSERT. Default: ``False``.

        A field left at ``None`` means "not provided": the column is left
        out of the INSERT and its ``DEFAULT`` applies. To insert NULL,
        set the field to ``half_orm.null.NULL``. See *Fundamentals*,
        "NULL vs None".

        Returns:
            dict: the inserted row.

        Raises:
            ReadOnlyRelationError: if the relation is a view or other
                non-writable kind.

        Example:
            Insert an author:
                ```python
                alice = Author(
                    first_name='Alice', last_name='Martin',
                    email='alice@example.com',
                ).ho_insert()
                alice['id']   # 1
                ```
        """
        query, vals = self._ho_prep_insert(*args, upsert=upsert)
        with self.__execute(query, vals) as cursor:
            res = cursor.fetchall() or [{}]
            return res[0]

    @classmethod
    def ho_copy(cls, data, columns=None) -> int:
        """Load rows into the table using PostgreSQL ``COPY FROM``. *Executes SQL.*

        Much faster than repeated :meth:`ho_insert` calls for bulk loads.
        No ``RETURNING`` is supported — the number of inserted rows is returned
        instead.

        *New in version 0.18.12.*

        Args:
            data: either a ``list[dict]`` (column names are taken from the keys
                of the first dict) or a file-like object opened in text mode
                (CSV with a header row, or headerless if ``columns`` is given).
            columns (list[str] | None): explicit column list. Required when
                *data* is a headerless file-like object; ignored when *data* is
                a ``list[dict]``.

        Returns:
            int: number of rows inserted.

        Raises:
            ReadOnlyRelationError: if the relation is a view or other
                non-writable kind.
            ValueError: if *data* is empty or *columns* is required but missing.

        Example:
            From a list of dicts:
                ```python
                n = Author.ho_copy([
                    {'first_name': 'Bob', 'last_name': 'Martin',
                     'birth_date': date(1980, 1, 1)},
                    {'first_name': 'Eve', 'last_name': 'Dupont',
                     'birth_date': date(1990, 5, 12)},
                ])
                print(n)  # 2
                ```

            From a CSV file (with header row):
                ```python
                with open('authors.csv') as f:
                    n = Author.ho_copy(f)
                ```

            From a headerless CSV file:
                ```python
                with open('authors_no_header.csv') as f:
                    n = Author.ho_copy(
                        f,
                        columns=['first_name', 'last_name', 'birth_date'],
                    )
                ```
        """
        obj = cls()
        obj._ho_check_writable()
        is_file = hasattr(data, 'read')
        columns = _ho_copy_columns(obj, data, columns, 'ho_copy')
        # The checked names are Python names; COPY wants the columns'.
        cols = ', '.join(_ho_quote_ident(obj._ho_fields[c].name) for c in columns)
        conn = cls._ho_model._connection

        if is_file:
            # File-like object — stream CSV directly into COPY
            stmt = f'copy {cls._qrn} ({cols}) from stdin (format csv)'
            count = 0
            with conn.cursor().copy(stmt) as copy:
                for line in data:
                    copy.write(line)
                    count += 1
            return count

        # list[dict]
        stmt = f'copy {cls._qrn} ({cols}) from stdin'
        with conn.cursor().copy(stmt) as copy:
            for row in data:
                copy.write_row([row[c] for c in columns])
        return len(data)

    def _ho_result_is_relation(self, *args) -> bool:
        """Returns True if ho_select(*args) produces a proper relation in the
        relational-theory sense: the relation has a primary key (views without
        a PK return False) and all PK fields are present in the result,
        guaranteeing that each tuple is uniquely identifiable.

        Used to decide whether automatic deduplication applies when JOINs are present.
        """
        if not self._ho_pkey:
            return False  # views or relations without a PK are not proper relations
        if not args:
            return True  # all fields selected — PK is necessarily included
        return all(pk in args for pk in self._ho_pkey)

    #@utils.trace
    def _ho_check_select_params(self, *args, order_by=None, limit=None, offset=None):
        """Check everything a caller can put into a SELECT that is *not* a
        bound parameter, and return the rendered ORDER BY clause (or ``None``).

        ``ho_select`` reaches the query builder by two routes — this one and
        ``_ho_prep_json_agg_select`` — and only the first used to run these
        checks, so the same argument was validated or not depending on
        whether ``json_agg`` was passed. Both call this now.

        Raises:
            ValueError: on a non-integer limit/offset or an unparsable order_by.
            UnknownAttributeError: on a column name the relation has not.
        """
        self._ho_check_colums(*args)
        for name, value in (('limit', limit), ('offset', offset)):
            # bool is an int in Python, and `limit True` is not SQL.
            if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
                raise ValueError(
                    f"{name} must be an integer, got {type(value).__name__!r}")
        if order_by is None:
            return None
        return _ho_parse_order_by(
            order_by, self._ho_fields, render=self.__order_by_column)

    def __order_by_column(self, py_name):
        """Render one ORDER BY column, named by its Python name.

        A column whose Python name is its SQL name is written as it always
        was, unqualified, which PostgreSQL resolves against the select list.
        One that was renamed is not in the select list under its own name:
        a plain SELECT orders by the qualified column; a UNION or EXCEPT
        can only order by an output column, which carries the Python name.
        """
        field = self._ho_fields[py_name]
        compound = (self._ho_union_branches is not None
                    or self._ho_except_branches is not None)
        if compound or field.name == py_name:
            return _ho_quote_ident(py_name)
        return f'r{self.ho_id}.{_ho_quote_ident(field.name)}'

    def _ho_prep_select_query(self, *args,
        distinct=False, order_by=None, limit=None, offset=None):
        """Validate select parameters and return (query, values, can_dedup, pk_names)."""
        order_by = self._ho_check_select_params(
            *args, order_by=order_by, limit=limit, offset=offset)
        distinct = 'distinct' if distinct else ''
        can_dedup = bool(self._ho_join_to) and self._ho_result_is_relation(*args)
        pk_names = list(self._ho_pkey.keys())
        query, values = self._ho_prep_select(
            *args, distinct=distinct, order_by=order_by, limit=limit, offset=offset)
        return query, values, can_dedup, pk_names

    def ho_select(self, *args,
        distinct:bool=False, order_by:Optional[str]=None,
        limit:Optional[int]=None, offset: Optional[int]=None,
        json_agg=None):
        """Enumerate the extension of this predicate. *Executes SQL.*

        This method is a generator. Without arguments it is equivalent to
        iterating directly on the relation object (``for row in rel:``).

        Args:
            *args: column names to project. If omitted, all columns are
                returned.
            distinct (bool): add ``DISTINCT`` to the SELECT. Default: ``False``.
            order_by (str): ``ORDER BY`` clause: a comma-separated list of
                ``<column> [asc|desc] [nulls first|last]``, e.g.
                ``'last_name, first_name desc'``. Column names are checked
                against the relation and quoted; an output-column ordinal
                (``'1 desc'``) is accepted too. Anything else — an
                expression, a function call, a qualified name — raises
                ``ValueError``, since the clause is interpolated into the
                query rather than bound as a parameter. Default: ``None``.
            limit (int): maximum number of rows to return. Default: ``None``.
            offset (int): number of rows to skip. Default: ``None``.
            json_agg (dict): aggregate already-set fkeys as JSON arrays via
                a ``LEFT JOIN`` + ``json_agg`` + ``GROUP BY`` on the primary key.

                Each entry maps a fkey attribute name to its spec:

                - ``[field, ...]`` — list of column names; alias = fkey attr name.
                - ``{'fields': [...], 'alias': 'name'}`` — explicit alias.
                - ``[]`` — empty list returns all columns via ``row_to_json``.
                - ``{'fields': [...], 'alias': 'name', 'distinct': True}`` —
                  deduplicate aggregated rows using a correlated subquery
                  (``SELECT DISTINCT … FROM … WHERE join_cond``) instead of a
                  LEFT JOIN.  Avoids duplicates produced by intermediate JOIN
                  multiplications.  Default: ``False``.

                The fkey must have been set via ``.fk_attr.set(rel)`` before
                calling ``ho_select``.

                The type of the aggregated value depends on the FK direction:

                - **reverse FK, non-unique** (one-to-many): a ``list`` of dicts,
                  empty (``[]``) when no related rows exist.
                - **reverse FK, unique** (one-to-one via UNIQUE or PK constraint):
                  a single ``dict``, or ``None`` when no related row exists.
                - **direct FK** (many-to-one): a single ``dict``, or ``None``
                  when the FK target is absent (nullable FK).

        Yields:
            dict: one row of the extension.

        Example:
            Project and sort:
                ```python
                for row in Author(last_name='Martin').ho_select('id', 'email', order_by='id'):
                    print(row)   # {'id': 1, 'email': 'alice@example.com'}
                ```

            Aggregate related rows as JSON (reverse FK):
                ```python
                alice = Author(last_name='Martin')
                alice.rfk_posts.set()   # join all posts
                for row in alice.ho_select(json_agg={'rfk_posts': ['id', 'title']}):
                    print(row['rfk_posts'])  # [{'id': 1, 'title': '...'}, ...]
                ```

            Chained FK (A ← B → C) — aggregate the leaf relation's data:
                ```python
                # For each post, collect the persons who commented on it.
                # post ← comment → person  (comment is the junction)
                post = Post(title='Hello')
                comment = Comment()
                comment.fk_author.set()   # chain: comment → person
                post.rfk_comments.set(comment)
                for row in post.ho_select(json_agg={'rfk_comments': ['last_name']}):
                    print(row['rfk_comments'])  # [{'last_name': '...'}, ...]
                ```

        *New in version 0.18.0:* ``distinct``, ``order_by``, ``limit`` and ``offset`` parameters.

        *New in version 0.18.6:* ``json_agg`` parameter.

        *Changed in version 0.18.7* **(breaking)**: direct FK and singleton reverse FK (UNIQUE/PK) in ``json_agg`` return a ``dict`` (or ``None``) instead of a list.
        """
        if json_agg is not None:
            query, values = self._ho_prep_json_agg_select(
                *args, json_agg=json_agg, distinct=distinct,
                order_by=order_by, limit=limit, offset=offset)
            with self.__execute(query, values) as cursor:
                yield from cursor
            return
        query, values, can_dedup, pk_names = self._ho_prep_select_query(
            *args, distinct=distinct, order_by=order_by, limit=limit, offset=offset)
        seen = set()
        dup_count = 0
        try:
            with self.__execute(query, values) as cursor:
                for elt in cursor:
                    row = elt
                    if can_dedup:
                        pk_key = tuple(row[pk] for pk in pk_names)
                        if pk_key in seen:
                            dup_count += 1
                            continue
                        seen.add(pk_key)
                    yield row
        finally:
            if dup_count:
                utils.warning(
                    f"{dup_count} duplicate(s) removed in"
                    f" ho_select on {self.__class__.__name__}."
                    f" Consider using distinct=True for better performance.\n"
                )

    def ho_assert_is_singleton(self):
        """Assert that this predicate identifies exactly one row, without querying the database.

        A predicate is a *singleton* when:

        * every field of a unique identifier (primary key or any
          ``UNIQUE NOT NULL`` constraint) is set with the ``=`` comparator, **or**
        * a FK join constrains a unique identifier of this relation: the fields
          on *this* side of the join form a PK or UNIQUE NOT NULL, and the
          corresponding fields on the joined relation are all fixed with ``=``.

        The check is purely structural — no SQL is executed.

        Returns:
            self — for chaining before a write operation.

        Raises:
            NotASingletonError: if no unique identifier is fully set.

        Example:
            ho_is_singleton usage:
                ```python
                # OK — id is the primary key
                Author(id=42).ho_assert_is_singleton()

                # OK — email has a UNIQUE NOT NULL constraint
                Author(email='alice@example.com').ho_assert_is_singleton()

                # Raises — last_name is not a unique identifier
                Author(last_name='Martin').ho_assert_is_singleton()

                # OK — FK navigation: comment.post_id fixes post.id (PK)
                Comment(post_id=42).fk_post().ho_assert_is_singleton()

                # Typical usage: guard a single-row write
                Author(id=42).ho_assert_is_singleton().ho_update(email='new@example.com')

                # Via FK navigation: delete the post linked to a specific comment
                Comment(post_id=42).fk_post().ho_assert_is_singleton().ho_delete()
                ```

        *New in version 0.18.0.*
        """
        def _fully_set(fields):
            return all(f.is_set() and f._comp() == '=' for f in fields.values())

        if self._ho_pkey and _fully_set(self._ho_pkey):
            return self
        for ukey in self._ho_ukeys:
            if _fully_set(ukey):
                return self
        # A FK join uniquely identifies self when:
        #   - the fields on self involved in the join form a PK or UNIQUE NOT NULL, AND
        #   - the corresponding fields on the joined relation are all fixed with '='.
        # A foreign key names its columns as the database does; everything
        # here is compared on those names, not on the Python ones.
        def _all_eq(names, rel):
            fields = [rel._ho_field_by_column(n) for n in names]
            return all(
                field is not None and field.is_set() and field._comp() == '='
                for field in fields)
        pk_columns = frozenset(field.name for field in self._ho_pkey.values())
        for fkey, fk_rel in self._ho_join_to.items():
            self_fields = frozenset(_ho_unquote_ident(n) for n in fkey.names)
            on_pk = bool(self._ho_pkey) and self_fields == pk_columns
            on_ukey = any(self_fields == frozenset(field.name for field in uk.values())
                          for uk in self._ho_ukeys)
            if (on_pk or on_ukey) and _all_eq(fkey.fk_names, fk_rel):
                return self
        if not self._ho_pkey and not self._ho_ukeys:
            raise relation_errors.NotASingletonError(
                f"{self.__class__.__name__} has no primary key or unique NOT NULL constraint.")
        raise relation_errors.NotASingletonError(
            f"No unique identifier fully set with '=' on {self.__class__.__name__}.")

    #@utils.trace
    def ho_get(self, *args: str) -> dict:
        """Fetch the single row matching this predicate from the database. *Executes SQL.*

        Guarantees that the predicate matches exactly one row and returns it as
        a plain ``dict`` mapping column names to their Python values.
        Issues a single ``SELECT … LIMIT 2`` query.

        Args:
            *args: optional column names to select.  If omitted, all columns
                are returned.

        Returns:
            dict: the matching row.

        Raises:
            NotFoundError: no row matches the predicate.
            MultipleRowsError: more than one row matches the predicate.

        Example:
            ho_get usage:
                ```python
                row = Person(last_name='Lagaffe', first_name='Gaston').ho_get()
                print(row['id'], row['last_name'])
                ```

        *Changed in version 1.0.0* **(breaking)**: returns a ``dict`` instead
        of a ``Relation`` object.  Raises :exc:`NotFoundError` or
        :exc:`MultipleRowsError` instead of the generic :exc:`ExpectedOneError`.
        """
        self._ho_check_colums(*args)
        rows = list(self.ho_select(*args, limit=2))
        if len(rows) == 0:
            raise relation_errors.NotFoundError(self)
        if len(rows) > 1:
            raise relation_errors.MultipleRowsError(self)
        return rows[0]

    async def ho_aget(self, *args: str) -> dict:
        """Async variant of ho_get. *Executes SQL.*

        Issues a single ``SELECT … LIMIT 2`` query and returns the matching
        row as a plain ``dict``.

        Args:
            *args: optional column names to select.  If omitted, all columns
                are returned.

        Returns:
            dict: the matching row.

        Raises:
            NotFoundError: no row matches the predicate.
            MultipleRowsError: more than one row matches the predicate.

        *New in version 1.0.0.*
        """
        self._ho_check_colums(*args)
        rows = await self.ho_aselect(*args, limit=2)
        if len(rows) == 0:
            raise relation_errors.NotFoundError(self)
        if len(rows) > 1:
            raise relation_errors.MultipleRowsError(self)
        return rows[0]

    #@utils.trace
    def __fkey_where(self, where, values):
        _, _, fk_fields, fk_query, fk_values = self.__what()
        if fk_fields:
            fk_where = " and ".join([f"({a}) in ({b})" for a, b in zip(fk_fields, fk_query)])
            if fk_where:
                where = f"{where} and {fk_where}" if where else fk_where
            values += fk_values
        return where, values

    #@utils.trace
    def _ho_writes_through_subquery(self):
        """True when UPDATE and DELETE must select their rows with a subquery.

        That is the case when the predicate carries FK joins, and when it is
        a UNION or EXCEPT container built by ``|`` or ``-`` (see ``__or__``
        and ``__sub__``): such a container has no join of its own, its
        operands do, and only the SELECT compiler knows how to combine them.
        Writing with the operands' WHERE clauses alone would drop their joins
        and touch rows outside the predicate.
        """
        return bool(self._ho_join_to
                    or self._ho_union_branches is not None
                    or self._ho_except_branches is not None)

    def _ho_prep_update(self, *args, update_all=False, **kwargs):
        """Prepare an UPDATE query. Returns (query, vals, update_args) or None if nothing to update."""
        self._ho_check_writable()
        if not (self.ho_is_set() or update_all):
            raise RuntimeError(
                f'Attempt to update all rows of {self.__class__.__name__}'
                ' without update_all being set to True!')
        _ = args and args != ('*',) and self._ho_check_colums(*args)
        self._ho_check_colums(*(kwargs.keys()))
        update_args = {key: value for key, value in kwargs.items() if value is not None}
        if not update_args:
            # None means "not provided": nothing is written. Say so at debug
            # level, for the caller who meant NULL (half_orm.null.NULL).
            _LOGGER.debug(
                '%s.ho_update: nothing to update, %s',
                self.__class__.__name__,
                f'every value is None: {", ".join(kwargs)}' if kwargs
                else 'no value given')
            return None
        self._ho_query_type = 'update'
        set_clause = []
        for field_name, new_value in update_args.items():
            col_name = self._ho_fields[field_name].name
            set_clause.append((f'{_ho_quote_ident(col_name)} = %s', new_value))
        if self._ho_writes_through_subquery():
            # Build a subquery to avoid any DB round-trip and to correctly
            # propagate JOIN constraints into the UPDATE predicate.
            pk_names = list(self._ho_pkey.keys())
            sub_sql, sub_vals = self._ho_prep_select(*pk_names)
            if len(pk_names) == 1:
                where = ASTRaw(
                    f'{self._ho_column_sql(pk_names[0])} in ({sub_sql})', sub_vals)
            else:
                pk_cols = ', '.join(self._ho_column_sql(pk) for pk in pk_names)
                where = ASTRaw(f'({pk_cols}) in ({sub_sql})', sub_vals)
            stmt = ASTUpdate(
                table=self._qrn,
                set_clause=set_clause,
                where=where,
                returning=ASTReturning(
                    [self._ho_column_sql(col, labelled=True)
                     for col in args]) if args else None,
            )
        else:
            _, where_expr = self.__where_args()
            fk_where_str, fk_values = self.__fkey_where('', [])
            stmt = ASTUpdate(
                table=self._qrn,
                set_clause=set_clause,
                where=where_expr,
                fk_where=fk_where_str or None,
                fk_values=fk_values,
                returning=ASTReturning(
                    [self._ho_column_sql(col, labelled=True)
                     for col in args]) if args else None,
            )
        query, vals = stmt.to_sql()
        return query, tuple(vals), update_args

    def ho_update(self, *args, update_all=False, **kwargs):
        """Update every row that satisfies the predicate. *Executes SQL.*

        Args:
            *args: column names to return from the updated rows. Pass
                ``'*'`` to return all columns. If omitted, nothing is returned.
            update_all (bool): must be ``True`` when ``self`` has no
                constraint set, to confirm the intent to update all rows.
                Default: ``False``.
            **kwargs: ``{column_name: new_value}`` pairs to apply.
                ``None`` means "not provided": that column is left
                unchanged. To set a column to NULL, pass
                ``half_orm.null.NULL``. When every value is ``None`` (or
                none is given), nothing is written and a ``DEBUG`` message
                is logged on the ``half_orm.relation`` logger. See
                *Fundamentals*, "NULL vs None".

        Returns:
            list[dict] | None: the updated rows if ``*args`` was provided,
            otherwise ``None``.

        Raises:
            RuntimeError: if no constraint is set and ``update_all`` is
                ``False``.

        Example:
            ho_update usage:
                ```python
                # Update a single row — guarded by singleton check
                Author(id=1).ho_assert_is_singleton().ho_update(email='new@example.com')

                # Update an entire subset at once
                Post(author_id=99).ho_update(content='[archived]')
                ```
        """
        prep = self._ho_prep_update(*args, update_all=update_all, **kwargs)
        if prep is None:
            return None
        query, vals, update_args = prep
        with self.__execute(query, vals) as cursor:
            for field_name, value in update_args.items():
                self._ho_fields[field_name].set(value)
            if args:
                return cursor.fetchall()
        return None

    def _ho_prep_delete(self, *args, delete_all=False):
        """Prepare a DELETE query. Returns (query, vals)."""
        self._ho_check_writable()
        _ = args and args != ('*',) and self._ho_check_colums(*args)
        if not (self.ho_is_set() or delete_all):
            raise RuntimeError(
                f'Attempt to delete all rows from {self.__class__.__name__}'
                ' without delete_all being set to True!')
        self._ho_query_type = 'delete'
        if self._ho_writes_through_subquery():
            # Build a subquery to avoid any DB round-trip and to correctly
            # propagate JOIN constraints into the DELETE predicate.
            pk_names = list(self._ho_pkey.keys())
            sub_sql, sub_vals = self._ho_prep_select(*pk_names)
            if len(pk_names) == 1:
                where = ASTRaw(
                    f'{self._ho_column_sql(pk_names[0])} in ({sub_sql})', sub_vals)
            else:
                pk_cols = ', '.join(self._ho_column_sql(pk) for pk in pk_names)
                where = ASTRaw(f'({pk_cols}) in ({sub_sql})', sub_vals)
            stmt = ASTDelete(
                table=self._qrn,
                where=where,
                returning=ASTReturning(
                    [self._ho_column_sql(col, labelled=True)
                     for col in args]) if args else None,
            )
        else:
            _, where_expr = self.__where_args()
            fk_where_str, fk_values = self.__fkey_where('', [])
            stmt = ASTDelete(
                table=self._qrn,
                where=where_expr,
                fk_where=fk_where_str or None,
                fk_values=fk_values,
                returning=ASTReturning(
                    [self._ho_column_sql(col, labelled=True)
                     for col in args]) if args else None,
            )
        query, vals = stmt.to_sql()
        return query, tuple(vals)

    #@utils.trace
    def ho_delete(self, *args, delete_all=False):
        """Remove every row that satisfies the predicate. *Executes SQL.*

        Args:
            *args: column names to return from the deleted rows. Pass
                ``'*'`` to return all columns.
            delete_all (bool): must be ``True`` when ``self`` has no
                constraint set, to confirm the intent to delete all rows: a
                safety guard against accidental mass deletions.
                Default: ``False``.

        Returns:
            list[dict] | None: the deleted rows if ``*args`` was provided,
            otherwise ``None``.

        Raises:
            RuntimeError: if the predicate is not set and ``delete_all``
                is ``False``.

        Example:
            ho_delete usage:
                ```python
                # Delete one identified row
                Author(id=99).ho_assert_is_singleton().ho_delete()

                # Delete all posts for a given author
                Post(author_id=1).ho_delete()

                # Delete all posts
                Post().ho_delete(delete_all=True)
                ```
        """
        query, vals = self._ho_prep_delete(*args, delete_all=delete_all)
        with self.__execute(query, vals) as cursor:
            if args:
                return cursor.fetchall()
        return None

    def ho_unfreeze(self):
        "Allow to add attributs to a relation"
        self._ho_isfrozen = False

    def ho_freeze(self):
        "set _ho_isfrozen to True."
        self._ho_isfrozen = True

    def __setattr__(self, key, value):
        """Sets an attribute as long as _ho_isfrozen is False

        The foreign keys properties are not detected by hasattr
        hence the line `_ = self.__dict__[key]` to double check if
        the attribute is really present.
        """
        if not hasattr(self, '_ho_isfrozen'):
            object.__setattr__(self, '_ho_isfrozen', False)
        if self._ho_isfrozen and not hasattr(self, key):
            raise relation_errors.IsFrozenError(self.__class__, key)
        if self.__dict__.get(key) and isinstance(self.__dict__[key], Field):
            self.__dict__[key].set(value)
            return
        object.__setattr__(self, key, value)

    #@utils.trace
    def __execute(self, query, values):
        if self._ho_model.sql_trace:
            caller_info = utils.get_caller_info(skip_frames=2)
            if caller_info:
                print(f"\n{utils.Color.blue('SQL TRACE')}:")
                print(f"  File: {caller_info['filename']}:{caller_info['lineno']}")
                print(f"  Function: {caller_info['function']}")
                print(f"  Code: {caller_info['code_context']}")
        return self._ho_model._execute_query(query, values, self._ho_mogrify)

    async def __aexecute(self, query, values):
        return await self._ho_model._aexecute_query(query, values)

    ho_model = _ModelOfRelation()
    """The [Model](model.md) of the relation's database, on the class and on
    its instances (read-only).

    A method of a relation class reaches the database through it, without
    importing the model: to call a function, or to run what the API cannot
    express.

    ```python
    class Post(model.get_relation_class('blog.post')):
        def trending(self, days):
            return self.ho_model.execute_function('blog.get_trending_posts', days)

    Post.ho_model is Post().ho_model    # True
    ```

    *New in version 2.2.0.*
    """

    @property
    def ho_id(self):
        """The number this relation is aliased by in a query (``r42``).

        Drawn from a counter rather than ``id(self)``, which put the object's
        heap address into every query -- and therefore into logs, error
        messages and pg_stat_statements. ``id()`` is also reused once an
        object is freed, so two relations could be handed the same alias.
        """
        return self._ho_id_cast or self._ho_alias_id

    @property
    def ho_only(self):
        "Returns the value of self._ho_only"
        return self._ho_only
    @ho_only.setter
    def ho_only(self, value):
        """Set the value of self._ho_only. Restrict the values of a query to
        the elements of the relation (no inherited values).
        """
        if value not in {True, False}:
            raise ValueError(f'{value} is not a bool!')
        self._ho_only = value

    def __py_field_name(self, name, field_num, declared=None):
        # An alias given to get_relation_class, then the name declared for
        # the column -- on the Model or in its comment -- then its own.
        py_name = self._ho_fields_aliases.get(name) or declared or name
        error = utils.check_attribute_name(py_name)
        if error is not None:
            utils.warning(f"{error}\n", 'HALFORM')
            return f'column{field_num}'
        return py_name

    def _ho_set_fields(self):
        """Initialise the fields of the relation."""
        _fields_metadata = self._ho_model._fields_metadata(self._t_fqrn)

        ukeys = set()
        for field_name, f_metadata in _fields_metadata.items():
            field = Field(field_name, self, f_metadata)
            field_name = self.__py_field_name(
                field_name, f_metadata['fieldnum'], f_metadata.get('ho_name'))
            self._ho_fields[field_name] = field
            setattr(self, field_name, field)
            fieldnum = field._fieldnum()
            self._ho_fields_by_fieldnum[fieldnum] = field
            if field._is_part_of_pk():
                self._ho_pkey[field_name] = field
            if field._is_unique():
                pkeynum = tuple(field._pkeynum())
                if field.is_not_null():
                    ukeys.add(pkeynum)
                elif pkeynum in ukeys:
                    ukeys.remove(pkeynum)
        self._ho_ukeys = []
        for ukey in ukeys:
            ho_ukey = {}
            for fieldnum in ukey:
                field = self._ho_fields_by_fieldnum[fieldnum]
                ho_ukey[field.name] = field
            self._ho_ukeys.append(ho_ukey)
        # If no PRIMARY KEY is defined, the first UNIQUE NOT NULL constraint
        # acts as the effective PK (FK references to it are valid in PostgreSQL).
        if not self._ho_pkey and self._ho_ukeys:
            self._ho_pkey = self._ho_ukeys[0]

    def _ho_set_fkeys(self):
        """Initialisation of the foreign keys of the relation"""
        #pylint: disable=import-outside-toplevel
        from half_orm.fkey import FKey

        _fkeys_metadata = self._ho_model._fkeys_metadata(self._t_fqrn)
        for fkeyname, f_metadata in _fkeys_metadata.items():
            self._ho_fkeys[fkeyname] = FKey(fkeyname, self, *f_metadata)
        if not self._ho_fkeys_properties:
            aliased_fkeys = set()
            if hasattr(self.__class__, 'Fkeys'):
                for key, value in self.Fkeys.items():
                    if key == '':  # we skip empty keys
                        continue
                    if isinstance(value, dict):
                        fkey = self._ho_build_view_fkey(key, value)
                        self._ho_fkeys[key] = fkey
                        self.__expose_fkey(key, fkey)
                        aliased_fkeys.add(key)
                    else:
                        try:
                            fkey = self._ho_fkeys[value]
                        except KeyError as exp:
                            raise relation_errors.WrongFkeyError(self, value) from exp
                        self.__check_alias(key, fkey)
                        self.__expose_fkey(key, fkey)
                        aliased_fkeys.add(value)
            # Auto-expose non-aliased FK with fk_/rfk_ prefix
            for fkeyname, fkey in self._ho_fkeys.items():
                if fkeyname in aliased_fkeys:
                    continue
                self.__expose_fkey(naming.fkey_attribute(fkeyname), fkey)
        self._ho_fkeys_properties = True

    def __name_taken(self, name):
        """What already answers to `name` on this relation, or None.

        Used for the alias the printed Fkeys template offers: an alias over a
        column or a name of Relation is refused, and one over an attribute of
        the class shadows it.
        """
        _, schema, relation = self._t_fqrn
        taken = self.__dict__.get(name)
        if isinstance(taken, Field):
            column = f"the column '{taken.name}' of {schema}.{relation}"
            if taken.name != name:
                column += f", reached as '{name}'"
            return column
        if name in self._ho_fkeys_attr:
            return f"the attribute of the foreign key '{taken.name}' of {schema}.{relation}"
        if naming.is_reserved(name):
            return "a name half_orm reserves for itself"
        for cls in type(self).__mro__:
            if name in cls.__dict__:
                return f"an attribute of {cls.__module__}.{cls.__qualname__}"
        if name in self.__dict__:
            return f"an attribute of this {type(self).__name__} instance"
        return None

    def _ho_reverse_name_origin(self, fkeyname):
        """Where the name of the reverse foreign key `fkeyname` was declared.

        Not kept in the metadata, and not needed there: the constraint is the
        direct foreign key of the referencing relation that leads here from
        the same columns to the same ones, and the declaration is on the
        Model if the Model names it, in the constraint's comment otherwise.
        """
        table_key, fields, ffields = self._ho_model._fkeys_metadata(
            self._t_fqrn)[fkeyname][:3]
        dotted = f'{table_key[1]}.{table_key[2]}'
        declared = fkeyname[len(naming.REVERSE_PREFIX):]
        constraints = [
            name for name, (target, target_fields, local_fields, *rest)
            in self._ho_model._fkeys_metadata(table_key).items()
            if not rest[2] and target == self._t_fqrn
            and list(target_fields) == list(ffields)
            and list(local_fields) == list(fields)]
        on_model = self._ho_model._reverse_names()
        for constraint in constraints:
            if on_model.get((dotted, constraint)) == declared:
                return (f"declared by Model(reverse_names={{({dotted!r}, "
                        f"{constraint!r}): {declared!r}}})")
        if len(constraints) == 1:
            return (f"declared by '@ho_reverse_name' in the comment of the "
                    f"constraint '{constraints[0]}' on {dotted}")
        listed = ', '.join(f"'{name}'" for name in constraints)
        return (f"declared by '@ho_reverse_name' in the comment of one of the "
                f"constraints {listed} on {dotted} (duplicates, same columns "
                f"and target: drop one rather than name it)")

    def __check_alias(self, alias, fkey):
        """Warn about an alias Python would read as another name.

        Written in a program, `obj.ｐｏｓｔｓ` is `obj.posts` (PEP 3131), not
        the attribute set under the alias. A derived name is not checked: it
        is the constraint's, and an alias is the way around it.
        """
        _, schema, relation = self._t_fqrn
        naming.misread_warning(
            alias, f"The alias in Fkeys of {type(self).__name__} for the "
            f"foreign key '{fkey.name}' of {schema}.{relation}",
            naming.REFUSED_ALIAS)

    def __expose_fkey(self, attr_name, fkey):
        """Make `fkey` an attribute of this relation.

        The names half_orm derives are checked when the catalog is read; an
        alias from ``Fkeys``, or a column renamed through ``fields_aliases``,
        arrives after that. Assigning over a column did not replace it: the
        assignment was taken as a constraint, and the foreign key object
        became the value the column was compared with.
        """
        taken = self.__dict__.get(attr_name)
        if isinstance(taken, Field) or naming.is_reserved(attr_name):
            _, schema, relation = self._t_fqrn
            if isinstance(taken, Field):
                members = [f"column '{taken.name}'", f"foreign key '{fkey.name}'"]
                hint = 'choose another alias in Fkeys, or another name for the column'
                kind = 'attribute'
            else:
                members = [f"foreign key '{fkey.name}'"]
                hint = 'half_orm uses this name itself: choose another alias in Fkeys'
                kind = 'reserved'
            raise model_errors.NamingError(self._dbname, [model_errors.NamingProblem(
                kind, attr_name, f'{schema}.{relation}', members, hint)])
        setattr(self, attr_name, fkey)
        self._ho_fkeys_attr.add(attr_name)

    def _ho_build_view_fkey(self, key, spec):
        """Build a FKey from an explicit dict spec (for views and materialised views).

        Args:
            key (str): the Fkeys dict key; must start with ``'rfk_'`` (reverse)
                or ``'fk_'`` (direct).
            spec (dict): ``{'to': 'schema.table', 'join': [(src_cols,), (tgt_cols,)]}``.

        Returns:
            FKey: ready-to-use foreign key instance.

        Raises:
            ValueError: if *key* has no valid prefix, *join* is malformed, or a
                source column does not exist in this relation.
        """
        #pylint: disable=import-outside-toplevel
        from half_orm.fkey import FKey

        if key.startswith('rfk_'):
            is_reverse = True
        elif key.startswith('fk_'):
            is_reverse = False
        else:
            raise ValueError(
                f"Fkeys key '{key}' must start with 'rfk_' or 'fk_' "
                f"when the value is a dict (relation: {self._qrn})")

        join = spec.get('join')
        if not join or len(join) != 2:
            raise ValueError(
                f"Fkeys['{key}']['join'] must be [source_cols, target_cols], "
                f"got {join!r}")

        source_cols = list(join[0])
        target_cols = list(join[1])

        # Validate source columns exist in this relation
        for col in source_cols:
            if col not in self._ho_fields:
                raise ValueError(
                    f"Fkeys['{key}']: column '{col}' not found in {self._qrn}. "
                    f"Available: {list(self._ho_fields.keys())}")

        # Convert 'schema.table' → (dbname, schema, table)
        to_qrn = spec['to']
        schema, table = self._ho_model._split_qtn(to_qrn)
        fk_sfqrn = (self._dbname, schema, table)

        return FKey(key, self, fk_sfqrn,
                    fk_names=target_cols, fields=source_cols,
                    is_reverse=is_reverse)

    @classmethod
    def _ho_dataclass_name(cls):
        database, schema, relation = cls._t_fqrn
        schemaname = ''.join([elt.capitalize() for elt in schema.split('.')])
        relationname = ''.join([elt.capitalize() for elt in relation.split('_')])
        return f'DC_{schemaname}{relationname}'

    def ho_dict(self):
        """Returns a dictionary containing only the values of the fields
        that are set."""
        return {key:field.value for key, field in self._ho_fields.items() if field.is_set()}

    def __to_dict_val_comp(self):
        """Returns a dictionary containing the values and comparators of the fields
        that are set."""
        return {key:(field._comp(), field.value) for key, field in
                self._ho_fields.items() if field.is_set()}

    def _ho_collect_constraints(self, seen=None):
        """Collect set fields from self and all FK-joined relations recursively.

        Returns a list of dicts::

            {
                'relation': ('schema.table', 'r<ho_id>'),
                'field':    '<column_name>',
                'comp':     '<comparator>',
                'value':    <python_value>,
            }
        """
        if seen is None:
            seen = set()
        if id(self) in seen:
            return []
        seen.add(id(self))
        _, schema, table = self._t_fqrn
        rel_id = (f'{schema}.{table}', f'r{self.ho_id}')
        constraints = [
            {'relation': rel_id, 'field': f.name, 'comp': f._comp(), 'value': f.value}
            for f in self._ho_fields.values() if f.is_set()
        ]
        for fk_rel in self._ho_join_to.values():
            constraints.extend(fk_rel._ho_collect_constraints(seen))
        return constraints

    def ho_where_display(self):
        """Returns the predicate as a (possibly nested) dict, or ``None`` if unconstrained.

        Every node in the tree — leaf, compound, or negation — always carries:

        - ``'tables'``: ``set[str]`` — all ``schema.table`` names involved
          (leaf: derived from the SQL AST; compound/neg: union of children).
        - ``'constraints'``: ``list[dict]`` — all leaf constraints, each with
          keys ``relation``, ``field``, ``comp``, ``value``
          (leaf: own fields; compound/neg: concatenation of children).

        A **leaf** node additionally has ``'joins'``, ``'where'``, ``'values'``,
        ``'table_path'`` and ``'neg'``. The last is ``True`` when the relation
        itself is negated (``~r`` on an operand carrying no set operator);
        a negated *compound* is reported as a negation node instead, so
        consumers that ignore ``'neg'`` would read a negated leaf as if it
        were not negated.


        A **compound** node (``|``, ``&``, ``-``) additionally has
        ``'operator'`` (``'or'``, ``'and'``, ``'and not'``),
        ``'left'``, and ``'right'``.

        A **negation** node (``~``) additionally has ``'operator': 'neg'``
        and ``'operand'``.

        Returns:
            dict | None: the predicate structure, or ``None`` if the relation
            has no constraint set.

        *New in version 0.18.0.*
        """
        if not self.ho_is_set():
            return None

        def _tables(node):
            return node.get('tables', set()) if node else set()

        def _constraints(node):
            return node.get('constraints', []) if node else []

        op = self._ho_set_operators.operator
        if op:
            left_node  = self._ho_set_operators.left.ho_where_display()
            right_rel  = self._ho_set_operators.right
            right_node = right_rel.ho_where_display() if right_rel is not None else None
            tables      = _tables(left_node) | _tables(right_node)
            constraints = _constraints(left_node) + _constraints(right_node)
            result = {
                'operator':    op,
                'left':        left_node,
                'tables':      tables,
                'constraints': constraints,
            }
            if right_node is not None:
                result['right'] = right_node
            if self._ho_neg:
                result = {
                    'operator':    'neg',
                    'operand':     result,
                    'tables':      tables,
                    'constraints': constraints,
                }
            return result

        saved_qtype = getattr(self, '_ho_query_type', None)
        self._ho_query_type = 'select'
        try:
            self.__get_from()
            expr = self.__where_expr(self.ho_id)
        finally:
            self._ho_query_type = saved_qtype
        joins = []
        all_values = []
        for join in self._ho_ast_joins:
            j_sql, j_vals = join.to_sql()
            joins.append(j_sql.strip())
            all_values.extend(j_vals)
        where = None
        if expr is not None:
            w_sql, w_vals = expr.to_sql()
            where = w_sql.replace(f'r{self.ho_id}.', '')
            all_values.extend(w_vals)
        if not joins and where is None:
            return None
        # Extract tables from the SQL AST — reliable even for unconstrained joins.
        # _ho_ast_joins is built with insert(0, ...) so it is in reverse traversal
        # order; reversing it gives FK navigation order (source → result).
        _, schema, table = self._t_fqrn
        self_table = f'{schema}.{table}'
        table_path = []
        for join in reversed(self._ho_ast_joins):
            m = re.match(r'"([^"]+)"\."([^"]+)"', join.table)
            if m:
                table_path.append(f'{m.group(1)}.{m.group(2)}')
        table_path.append(self_table)
        tables = set(table_path)
        return {
            'joins':       joins,
            'where':       where,
            'values':      [str(v) for v in all_values],
            'constraints': self._ho_collect_constraints(),
            'tables':      tables,
            'table_path':  table_path,
            'neg':         self._ho_neg,
        }

    def ho_read_set(self):
        """Returns the physical relations whose contents can change this result.

        Reading a view reads the relations it is defined over, and reading a
        table without ``ONLY`` reads its inheritance children as well. The two
        compose, so a view over an inherited table reaches that table's
        children. Foreign-key navigation adds the relations it joins. Views
        are absent from the result, having no rows of their own.

        An application cache can index its entries by these names and drop the
        ones a write touches. Note the boundary: this catches writes issued by
        this process. Another client writing to the database leaves the cache
        stale, so the scheme suits data that changes rarely and through one
        application. Cross-process invalidation needs ``LISTEN``/``NOTIFY``
        and triggers, which is the application's business, not the library's.

        The answer depends only on the schema. It is computed once per
        relation and dropped by ``reconnect(reload=True)``.

        Returns:
            frozenset[str]: ``'schema.name'`` for each physical relation read.

        Example:
            Drop the cache entries a write invalidates:
                ```python
                class QueryCache:
                    def __init__(self):
                        self._rows, self._by_table = {}, {}

                    def rows(self, rel):
                        key = rel.ho_structural_key()
                        if key not in self._rows:
                            self._rows[key] = list(rel.ho_select())
                            for table in rel.ho_read_set():
                                self._by_table.setdefault(table, set()).add(key)
                        return self._rows[key]

                    def invalidate(self, table):
                        for key in self._by_table.pop(table, ()):
                            self._rows.pop(key, None)

                cache.invalidate('blog.post')   # after a write on blog.post
                ```

        *New in version 1.2.0.*
        """
        _, schema, relname = self._t_fqrn
        read = set(self._ho_model._read_set(schema, relname, self._ho_only))
        node = self.ho_where_display()
        if node:
            for qualified in node.get('tables', ()):
                # 'schema.name', and either part may itself contain a dot.
                other_schema, other_name = self._ho_model._split_qtn(qualified)
                if (other_schema, other_name) != (schema, relname):
                    read |= self._ho_model._read_set(other_schema, other_name)
        return frozenset(read)

    def ho_structural_key(self):
        """Returns a hashable, canonical key for this relation's structure.

        The key identifies *how the question was asked*: the relation, and the
        shape of the predicate built on it. It is a pure function of the
        object, issues no query, and can be used as a dictionary key or a set
        member, which a ``Relation`` itself cannot be: defining ``__eq__`` as
        set equality makes instances unhashable, since no pure function of the
        object can track an equality that depends on the current state of the
        database.

        Two relations with the same key always denote the same query. The
        converse does not hold: ``Person(last_name='Martin')`` and
        ``Person(first_name='Jo')`` may match the same rows today and still
        have different keys. The error is therefore always on the safe side —
        a cache keyed this way may miss, never return the wrong rows.

        Operand order is normalised for the commutative operators, so ``a | b``
        and ``b | a`` share a key. No attempt is made to reconcile predicates
        that are logically equivalent but structurally different; that is query
        equivalence, which is NP-complete for conjunctive queries under set
        semantics, and not the business of a hash key.

        The key is recomputed on each call, in time proportional to the size of
        the predicate: a ``Relation`` is mutable, so caching it would be wrong
        without invalidation.

        Arguments passed to the terminal method are **not** part of the key.
        ``ho_select()`` and ``ho_select(limit=10)`` run on the same relation
        and share a key, so a cache must be keyed on the call, not on the
        relation alone, whenever those arguments vary.

        Returns:
            tuple: ``((fqrn, only), canonical_predicate)``, where *fqrn* is the
            ``(database, schema, relation)`` triple, *only* says whether the
            query reads the relation with ``ONLY``, excluding the rows of its
            inheritance children, and the last member is ``None`` when the
            relation is unconstrained.

        Example:
            Memoise results in the application, since halfORM keeps no cache
            of its own:
                ```python
                cache = {}

                def rows(rel):
                    key = rel.ho_structural_key()
                    if key not in cache:
                        cache[key] = list(rel.ho_select())
                    return cache[key]

                rows(Post(published=True))               # one query
                rows(Post(published=True))               # served from cache
                rows(Author(name='Alice').rfk_posts())   # other key, one query
                ```

            Issue each query once when several code paths build predicates
            independently:
                ```python
                wanted, seen = [], set()
                for spec in report_specs:
                    rel = build_predicate(spec)
                    if (key := rel.ho_structural_key()) not in seen:
                        seen.add(key)
                        wanted.append(rel)
                ```

        *New in version 1.2.0.*
        """
        return ((self._t_fqrn, self._ho_only),
                canonical_predicate(self.ho_where_display()))

    def __repr__(self):

        fkeys_usage = """\
Foreign keys (direct and reverse) are accessible with the keys of the Fkeys dictionary below.
Copy/paste the Fkeys dictionary and replace the key with the alias you want to use instead.

Fkeys = {"""

        rel_kind = self._ho_kind
        ret = []
        database, schema, relation = self._t_fqrn
        ret.append(f"DATABASE: {database}")
        ret.append(f"SCHEMA: {schema}")
        ret.append(f"{rel_kind.upper()}: {relation}\n")
        if self._ho_metadata['description']:
            ret.append(f"DESCRIPTION:\n{self._ho_metadata['description']}")
        ret.append('FIELDS:')
        mx_fld_n_len = 0
        for field_name in self._ho_fields.keys():
            mx_fld_n_len = max(mx_fld_n_len, len(field_name))
        for field_name, field in self._ho_fields.items():
            field_desc = f"- {field_name}:{' ' * (mx_fld_n_len + 1 - len(field_name))}{repr(field)}"
            error = utils.check_attribute_name(field.name)
            if error and not field.name in self._ho_fields_aliases:
                field_desc = f'{field_desc} --- FIX ME! {error}'
            ret.append(field_desc)
        ret.append('')
        pkey = self._ho_model._pkey_constraint(self._t_fqrn)
        if pkey:
            ret.append(f"PRIMARY KEY ({', '.join(pkey)})")
        for uniq in self._ho_model._unique_constraints_list(self._t_fqrn):
            ret.append(f"UNIQUE CONSTRAINT ({', '.join(uniq)})")
        if self._ho_fkeys.keys():
            plur = 'S' if len(self._ho_fkeys) > 1 else ''
            ret.append(f'FOREIGN KEY{plur}:')
            for fkey in self._ho_fkeys.values():
                ret.append(repr(fkey))
            ret.append('')
            fkey_to_attr = {}
            for attr_name in self._ho_fkeys_attr:
                fkey_obj = getattr(self, attr_name, None)
                for fkeyname, fkey in self._ho_fkeys.items():
                    if fkey is fkey_obj:
                        fkey_to_attr[fkeyname] = attr_name
                        break
            # A reverse key given a name of its own is offered under that
            # name: it is the alias one would choose. When the name is taken,
            # the derived attribute is kept and the line says why, and where
            # each of the two names comes from.
            fix_me = {}
            fkeys_metadata = self._ho_model._fkeys_metadata(self._t_fqrn)
            for fkeyname, metadata in fkeys_metadata.items():
                declared = naming.declared_reverse_name(
                    fkeyname, metadata[0], metadata[1])
                if not declared or fkeyname not in fkey_to_attr:
                    continue
                taken = self.__name_taken(declared)
                if taken:
                    fix_me[fkeyname] = (
                        f"FIX ME! '{declared}', {self._ho_reverse_name_origin(fkeyname)}, "
                        f"is {taken}. Choose another alias for this foreign key, "
                        "or declare another name")
                else:
                    fkey_to_attr[fkeyname] = declared
            ret.append(fkeys_usage)
            if hasattr(self, 'Fkeys'):
                for key, value in self.Fkeys.items():
                    fkey_to_attr[value] = key
                    fix_me.pop(value, None)
            for fkey in self._ho_fkeys:
                if fkey in fkey_to_attr: # skip joins
                    line = f"    '{fkey_to_attr[fkey]}': '{fkey}',"
                    if fkey in fix_me:
                        line = f"{line}  # {fix_me[fkey]}"
                    ret.append(line)
            ret.append('}')
        return '\n'.join(ret)

    def ho_is_set(self):
        """Return True if one field at least is set or if self has been
        constrained by at least one of its foreign keys or self is the
        result of a combination of Relations (using set operators) where
        at least one operand is itself constrained.
        """
        joined_to = any(jt_.ho_is_set() for jt_ in self._ho_join_to.values())
        op = self._ho_set_operators.operator
        if op:
            left_set = self._ho_set_operators.left.ho_is_set()
            right = self._ho_set_operators.right
            right_set = right is not None and right.ho_is_set()
            if op == "or":
                # A() | B → all rows if any operand is unconstrained
                set_op_constrained = left_set and right_set
            else:
                # "and" / "and not": unconstrained operand is transparent
                set_op_constrained = left_set or right_set
        else:
            set_op_constrained = False
        return (joined_to or set_op_constrained or bool(self._ho_neg) or
                bool({field for field in self._ho_fields.values() if field.is_set()}))

    def __get_set_fields(self):
        """Returns a list containing only the fields that are set."""
        return [field for field in self._ho_fields.values() if field.is_set()]

    #@utils.trace
    def __walk_op(self, rel_id_, _in_set_op_=False):
        """Walk the set operators tree and return an Expr node (or None).

        _in_set_op_: True when called as a child of a set operator. An
        unconstrained leaf must produce TRUE in that context so that it
        can be combined with AND / OR / NOT without generating invalid SQL.
        At the top level (False) an unconstrained leaf returns None so the
        WHERE clause is omitted entirely.
        """
        if self._ho_set_operators.operator:
            left = self._ho_set_operators.left
            left._ho_query_type = self._ho_query_type
            left_expr = left.__walk_op(rel_id_, True)

            if self._ho_set_operators.right is not None:
                right = self._ho_set_operators.right
                right._ho_query_type = self._ho_query_type
                right_expr = right.__walk_op(rel_id_, True)
                inner = ASTSetOp(
                    left=ASTGroup(left_expr),
                    operator=self._ho_set_operators.operator,
                    right=ASTGroup(right_expr),
                )
            else:
                inner = ASTGroup(left_expr)

            inner = ASTGroup(inner)
            if self._ho_neg:
                inner = ASTNot(inner)
            return inner
        else:
            expr = self.__where_expr(rel_id_)
            if expr is None:
                if _in_set_op_:
                    return ASTRaw("TRUE")
                return None
            return expr

    def _ho_sql_id(self):
        """Returns the FQRN as alias for the sql query."""
        return f"{self._qrn} as r{self.ho_id}"

    #@utils.trace
    def __get_from(self, orig_rel=None, deja_vu=None):
        """Constructs the AST join nodes for self."""
        if deja_vu is None:
            orig_rel = self
            self._ho_ast_joins = []
            deja_vu = {self.ho_id:[(self, None)]}
        for fkey, fk_rel in self._ho_join_to.items():
            fk_rel._ho_query_type = orig_rel._ho_query_type
            if fk_rel.ho_id not in deja_vu:
                deja_vu[fk_rel.ho_id] = []
            elif deja_vu[fk_rel.ho_id]:
                # fk_rel already joined (two fkeys pointing to the same relation)
                continue
            fk_rel.__get_from(orig_rel, deja_vu)
            deja_vu[fk_rel.ho_id].append((fk_rel, fkey))
            _, where_expr = fk_rel.__where_args()
            orig_rel._ho_ast_joins.insert(0, ASTJoin(
                table=fk_rel._ho_sql_id(),
                on=fkey._join_query(self),
                where=where_expr,
            ))

    #@utils.trace
    def __where_expr(self, rel_id_):
        """Returns an Expr node for this relation's field constraints, or None."""
        field_exprs = [
            field._where_expr(self._ho_query_type, rel_id_)
            for field in self.__get_set_fields()
        ]
        if not field_exprs:
            if self._ho_neg:
                return ASTRaw("FALSE")
            return None
        expr = ASTAnd(field_exprs) if len(field_exprs) > 1 else field_exprs[0]
        expr = ASTGroup(expr)
        if self._ho_neg:
            expr = ASTNot(expr)
        return expr

    #@utils.trace
    def __where_args(self, *args):
        """Returns the columns expression and WHERE Expr node.
        """
        rel_id_ = self.ho_id
        what = self._ho_star_sql(f'r{rel_id_}.')
        if args:
            what = ', '.join(
                [f'r{rel_id_}.{self._ho_column_sql(arg, labelled=True)}'
                 for arg in args])
        where_expr = self.__walk_op(rel_id_)
        return what, where_expr

    def _ho_build_select_ast(self, *args,
        distinct: str = '', order_by: str = None,
        limit: int = None, offset: int = None) -> ASTSelect:
        """Build and return an :class:`~half_orm.sql_ast.Select` node.

        This is the counterpart of :meth:`_ho_prep_select` for use in compound
        statements (UNION, EXCEPT) where each branch must remain an independent
        ``Select`` node that :class:`~half_orm.sql_ast.CompoundSelect` can
        assemble.  Callers that only need the final SQL string should use
        :meth:`_ho_prep_select` instead.
        """
        from half_orm.fkey import FKey

        # Initialize state
        self._ho_ast_joins = []
        self._ho_query_type = 'select'

        # Get columns and WHERE expression
        what, where_expr = self.__where_args(*args)

        # Build joins (populates _ho_ast_joins)
        self.__get_from()

        # Validate FKeys
        for fkey_name in self._ho_fkeys_attr:
            fkey_cls = self.__dict__[fkey_name].__class__
            if fkey_cls != FKey:
                raise RuntimeError(
                    f'self.{fkey_name} is not a FKey (got a {fkey_cls.__name__} object instead).\n'
                    f'- use: self.{fkey_name}.set({fkey_cls.__name__}(...))\n'
                    f'- not: self.{fkey_name} = {fkey_cls.__name__}(...)'
                )

        # Deduplicate joins by table alias
        seen_tables: set = set()
        unique_joins = []
        for j in self._ho_ast_joins:
            if j.table not in seen_tables:
                seen_tables.add(j.table)
                unique_joins.append(j)

        return ASTSelect(
            columns=[what],
            from_table=self._ho_sql_id(),
            only=bool(self._ho_only),
            joins=unique_joins,
            where=where_expr,
            distinct=bool(distinct),
            order_by=order_by,
            limit=limit,
            offset=offset,
        )

    def _ho_prep_union_select(self, *args,
        distinct: str = '', order_by: str = None,
        limit: int = None, offset: int = None):
        """Generate UNION SQL for ``|`` when FK joins make JOIN+WHERE incorrect.

        Each branch is rendered as an independent :class:`~half_orm.sql_ast.Select`
        node so that incompatible JOIN structures (different FK paths or different
        constraints on the same table) are kept separate.  The branches are
        combined by :class:`~half_orm.sql_ast.CompoundSelect` using ``UNION``
        (which deduplicates rows across branches).
        """
        def collect_branches(rel):
            """Flatten nested UNION trees into a flat list of leaf branches."""
            if rel._ho_union_branches is None:
                return [rel]
            left, right = rel._ho_union_branches
            return collect_branches(left) + collect_branches(right)

        branch_asts = [
            branch._ho_build_select_ast(*args, distinct=distinct)
            for branch in collect_branches(self)
        ]
        return ASTCompoundSelect(
            operator='UNION',
            branches=branch_asts,
            order_by=order_by,
            limit=limit,
            offset=offset,
        ).to_sql()

    def _ho_prep_except_select(self, *args,
        distinct: str = '', order_by: str = None,
        limit: int = None, offset: int = None):
        """Generate EXCEPT SQL for ``-`` when FK joins make JOIN+WHERE incorrect.

        Each side is rendered as an independent :class:`~half_orm.sql_ast.Select`
        node so that incompatible JOIN structures are kept separate.
        :class:`~half_orm.sql_ast.CompoundSelect` assembles them with ``EXCEPT``,
        which eliminates rows of the left branch that appear in the right branch.
        """
        left, right = self._ho_except_branches
        return ASTCompoundSelect(
            operator='EXCEPT',
            branches=[
                left._ho_build_select_ast(*args, distinct=distinct),
                right._ho_build_select_ast(*args, distinct=distinct),
            ],
            order_by=order_by,
            limit=limit,
            offset=offset,
        ).to_sql()

    #@utils.trace
    def _ho_prep_select(self, *args,
        distinct: str = '', order_by: str = None,
        limit: int = None, offset: int = None):

        if self._ho_except_branches is not None:
            return self._ho_prep_except_select(
                *args, distinct=distinct,
                order_by=order_by, limit=limit, offset=offset)

        if self._ho_union_branches is not None:
            return self._ho_prep_union_select(
                *args, distinct=distinct,
                order_by=order_by, limit=limit, offset=offset)

        return self._ho_build_select_ast(
            *args, distinct=distinct,
            order_by=order_by, limit=limit, offset=offset,
        ).to_sql()

    def _ho_prep_json_agg_select(self, *args, json_agg, distinct=False,
        order_by=None, limit=None, offset=None):
        """Prepare a SELECT with json_agg aggregation.

        Parameters
        ----------
        json_agg : dict
            Each entry maps a fkey attribute to its aggregation spec.
            The spec can be:

            * a **list** ``[*fields]``: the fkey attribute name is used as
              the output column name.
            * a **dict** with optional keys:

              - ``'fields'`` — list of column names, pulled from the
                **leaf** relation of the FK chain set via `.set()` (empty =
                all of the leaf's columns via ``row_to_json``). This
                meaning does not change when the chain has more than one
                hop — see ``test_chained_fk_returns_list_of_leaf`` in
                ``test/fkeys/json_agg_test.py``, which already relies on a
                bare ``{'fields': [...]}`` pulling only from the leaf.
              - ``'alias'`` — output column name (default: fkey attr name).
              - ``'distinct'`` — ``True`` to deduplicate aggregated rows via
                a correlated subquery instead of a LEFT JOIN.  Default:
                ``False``.
              - ``'intermediate_nodes'`` — optional, recursively-shaped dict
                (``{'fields': [...], 'intermediate_nodes': {...}}``) letting
                you ALSO pull fields from the hops strictly *between*
                `fk_rel` and the leaf — one level of nesting per hop, in
                chain order. Purely additive: omit it and behavior is
                identical to today. All fields (leaf's + every intermediate
                hop's) are merged into one flat JSON object per row — not
                nested — so field names must be unique across the whole
                chain (a collision raises ``RuntimeError``), and using it
                requires the leaf's own ``'fields'`` to be an explicit,
                non-empty list (no scalar-field mode, no whole-row
                ``row_to_json`` default) since there'd be no single
                sensible object to merge those into.
        """
        from half_orm.fkey import FKey

        self._ho_query_type = 'select'

        # This path bypasses `_ho_prep_select_query`, so it has to run its
        # checks itself: __where_args interpolates *args straight into the
        # projection list, and order_by/limit/offset go raw into the clause.
        order_by = self._ho_check_select_params(
            *args, order_by=order_by, limit=limit, offset=offset)

        what, where_expr = self.__where_args(*args)
        columns = [what]
        if not self._ho_pkey:
            raise RuntimeError(
                f"ho_select(json_agg=...) requires the main relation to have a primary key "
                f"({self._qrn} has none).")

        # Pre-validate all json_agg FKeys before touching _ho_join_to.
        json_agg_resolved = {}  # fkey_attr → (fkey, spec, fk_rel)
        for fkey_attr, spec in json_agg.items():
            fkey = self.__dict__.get(fkey_attr)
            if not isinstance(fkey, FKey):
                raise RuntimeError(
                    f"self.{fkey_attr} is not a FKey"
                    + (f" (got {type(fkey).__name__})" if fkey is not None else " (not found)"))
            fk_rel = self._ho_join_to.get(fkey)
            if fk_rel is None:
                raise RuntimeError(
                    f"self.{fkey_attr} has not been set. Call self.{fkey_attr}.set(...) first.")
            json_agg_resolved[fkey_attr] = (fkey, spec, fk_rel)

        # Build constraint-chain INNER JOINs via __get_from(), temporarily removing
        # the json_agg FKeys so they are not duplicated by the LEFT JOIN pass below.
        saved_fkeys = {fkey: self._ho_join_to.pop(fkey)
                       for _, (fkey, _, _) in json_agg_resolved.items()}
        self.__get_from()   # resets _ho_ast_joins, then adds constraint-chain JOINs
        self._ho_join_to.update(saved_fkeys)

        # First pass: for each json_agg entry, either build a LEFT JOIN (default)
        # or a correlated subquery (when spec contains 'distinct': True).
        #
        # LEFT JOIN entries are collected in `entries` for the second pass.
        # Correlated-subquery entries produce their column expression immediately.
        #
        # Each LEFT JOIN entry records (is_list, leaf_rel, alias, obj_expr) where:
        #   is_list  — True when the result should be a JSON array (GROUP BY needed)
        #   leaf_rel — the last relation in the chain (whose columns are aggregated)
        entries = []
        has_reverse = False
        for fkey_attr, spec in json_agg.items():
            fkey, spec, fk_rel = json_agg_resolved[fkey_attr]
            if isinstance(spec, dict):
                alias = spec.get('alias', fkey_attr)
                fields = spec.get('fields', [])
                use_distinct = spec.get('distinct', False)
            else:
                alias = fkey_attr
                fields = spec   # str → scalar list; list → dict list
                use_distinct = False

            # str fields → flat list of scalars (no column-name key in output)
            scalar_mode = isinstance(fields, str)
            if not scalar_mode:
                fields = list(fields)

            has_intermediate = isinstance(spec, dict) and spec.get('intermediate_nodes')
            if has_intermediate and scalar_mode:
                raise RuntimeError(
                    f"json_agg: '{fkey_attr}' can't combine 'intermediate_nodes' with scalar-field "
                    f"mode — use an explicit 'fields' list so hops can be merged into one object.")
            if has_intermediate and not fields:
                raise RuntimeError(
                    f"json_agg: '{fkey_attr}' can't combine 'intermediate_nodes' with an empty/"
                    f"whole-row 'fields' — provide an explicit non-empty 'fields' list at the leaf.")

            fk_rel._ho_query_type = 'select'
            is_list = fkey.is_reverse and not fkey.is_singleton

            if use_distinct:
                # --- correlated subquery (DISTINCT) ----------------------------
                # Build the subquery FROM/WHERE by following the FK chain.
                # The first join condition references `self` (outer query alias),
                # making the subquery correlated.
                from_parts = [fk_rel._ho_sql_id()]
                where_parts = [fkey._join_query(self)]
                fk_where_expr = fk_rel.__where_expr(fk_rel.ho_id)
                if fk_where_expr:
                    w_sql, _ = fk_where_expr.to_sql()
                    where_parts.append(w_sql)

                hops, chain_has_list = _ho_walk_fk_chain(fk_rel)
                is_list = is_list or chain_has_list
                current_rel = fk_rel
                for chained_fkey, chained_rel in hops:
                    from_parts.append(
                        f'join {chained_rel._ho_sql_id()} on {chained_fkey._join_query(current_rel)}')
                    chained_where = chained_rel.__where_expr(chained_rel.ho_id)
                    if chained_where:
                        w_sql, _ = chained_where.to_sql()
                        where_parts.append(w_sql)
                    current_rel = chained_rel
                leaf_rel = current_rel

                rel_id = f'r{leaf_rel.ho_id}'
                # Use jsonb_build_object / to_jsonb so that DISTINCT has an
                # equality operator to work with (json type has none).
                if scalar_mode:
                    _ho_check_json_agg_field(leaf_rel, fields, fkey_attr)
                    obj_expr = f'{rel_id}.{_ho_quote_ident(leaf_rel._ho_fields[fields].name)}'
                else:
                    pairs = _ho_build_json_agg_pairs(fk_rel, hops, spec, fields, fkey_attr)
                    if pairs:
                        obj_pairs = ', '.join(
                            f'{_ho_quote_literal(f)}, '
                            f'r{rel.ho_id}.{_ho_quote_ident(rel._ho_fields[f].name)}'
                            for f, rel in pairs)
                        obj_expr = f'jsonb_build_object({obj_pairs})'
                    else:
                        obj_expr = leaf_rel._ho_row_json_sql(binary=True)

                from_sql = ' '.join(from_parts)
                where_sql = ' and '.join(where_parts)
                if is_list:
                    sub = (f'select distinct {obj_expr} as __obj'
                           f' from {from_sql} where {where_sql}')
                    # ORDER BY makes jsonb_agg deterministic so that duplicate
                    # outer rows (from constraint-chain joins re-evaluating the
                    # correlated subquery) produce identical arrays — required
                    # for outer SELECT DISTINCT to collapse them.
                    col_expr = (f"coalesce((select jsonb_agg(t.__obj order by t.__obj)"
                                f" from ({sub}) t), '[]'::jsonb)")
                else:
                    col_expr = f'(select {obj_expr} from {from_sql} where {where_sql})'
                columns.append(f'{col_expr} as {_ho_quote_ident(alias)}')

            else:
                # --- LEFT JOIN (default) ---------------------------------------
                fk_where_expr = fk_rel.__where_expr(fk_rel.ho_id)
                self._ho_ast_joins.append(ASTJoin(
                    table=fk_rel._ho_sql_id(),
                    on=fkey._join_query(self),
                    where=fk_where_expr,
                    join_type='left join',
                ))

                hops, chain_has_list = _ho_walk_fk_chain(fk_rel)
                is_list = is_list or chain_has_list
                for chained_fkey, chained_rel in hops:
                    chained_where = chained_rel.__where_expr(chained_rel.ho_id)
                    self._ho_ast_joins.append(ASTJoin(
                        table=chained_rel._ho_sql_id(),
                        on=chained_fkey._join_query(self),
                        where=chained_where,
                        join_type='left join',
                    ))
                leaf_rel = hops[-1][1] if hops else fk_rel

                rel_id = f'r{leaf_rel.ho_id}'
                if scalar_mode:
                    _ho_check_json_agg_field(leaf_rel, fields, fkey_attr)
                    obj_expr = f'{rel_id}.{_ho_quote_ident(leaf_rel._ho_fields[fields].name)}'
                else:
                    pairs = _ho_build_json_agg_pairs(fk_rel, hops, spec, fields, fkey_attr)
                    if pairs:
                        obj_pairs = ', '.join(
                            f'{_ho_quote_literal(f)}, '
                            f'r{rel.ho_id}.{_ho_quote_ident(rel._ho_fields[f].name)}'
                            for f, rel in pairs)
                        # Use jsonb when outer SELECT DISTINCT is requested (json has no equality op).
                        obj_expr = (
                            f'jsonb_build_object({obj_pairs})' if distinct
                            else f'json_build_object({obj_pairs})'
                        )
                    else:
                        obj_expr = leaf_rel._ho_row_json_sql(binary=bool(distinct))

                if is_list:
                    has_reverse = True
                entries.append((is_list, leaf_rel, alias, obj_expr))

        # Second pass: build column expressions.
        # GROUP BY is required only when at least one entry produces a list.
        # Scalar entries (dict/None) need special treatment when GROUP BY is present.
        agg_fn   = 'jsonb_agg' if distinct else 'json_agg'
        empty_arr = "'[]'::jsonb" if distinct else "'[]'::json"
        for is_list, leaf_rel, alias, obj_expr in entries:
            is_scalar = not is_list
            if not is_scalar:
                # list result: aggregate leaf rows into a JSON array
                rel_id = f'r{leaf_rel.ho_id}'
                fk_pk_fields = list(leaf_rel._ho_pkey.keys())
                filter_clause = (
                    f' filter (where {rel_id}.{_ho_quote_ident(fk_pk_fields[0])} is not null)'
                    if fk_pk_fields else ''
                )
                columns.append(
                    f"coalesce({agg_fn}({obj_expr}){filter_clause}, {empty_arr})"
                    f" as {_ho_quote_ident(alias)}"""
                )
            else:
                # scalar result: at most one leaf row → dict or NULL.
                # When GROUP BY is present wrap in agg_fn and extract element 0.
                if has_reverse:
                    rel_id = f'r{leaf_rel.ho_id}'
                    fk_pk_fields = list(leaf_rel._ho_pkey.keys())
                    filter_clause = (
                        f' filter (where {rel_id}.{_ho_quote_ident(fk_pk_fields[0])} is not null)'
                        if fk_pk_fields else ''
                    )
                    col_expr = f'({agg_fn}({obj_expr}){filter_clause})->0'
                else:
                    col_expr = obj_expr
                columns.append(f'{col_expr} as {_ho_quote_ident(alias)}')

        group_by = ([f'r{self.ho_id}.{_ho_quote_ident(pk)}' for pk in self._ho_pkey]
                    if has_reverse else [])

        stmt = ASTSelect(
            columns=columns,
            from_table=self._ho_sql_id(),
            only=bool(self._ho_only),
            joins=self._ho_ast_joins,
            where=where_expr,
            distinct=distinct,
            group_by=group_by,
            order_by=order_by,
            limit=limit,
            offset=offset,
        )
        return stmt.to_sql()

    def ho_unaccent(self, *fields_names):
        "Sets unaccent for each field listed in fields_names"
        for field_name in fields_names:
            if not isinstance(self.__dict__[field_name], Field):
                raise ValueError(f'{field_name} is not a Field!')
            self.__dict__[field_name].unaccent = True
        return self

    def ho_mogrify(self):
        """Print the SQL SELECT that would be executed and return ``self``.

        Activates SQL tracing for the next query on this object. The query
        is printed to stderr when the next executor is called. Useful for
        debugging predicate composition.

        Returns:
            self — for chaining.

        Example:
            ```python
            Author(last_name='Martin').ho_mogrify().ho_count()
            ```
            displays:
            ```sql
            select
            count(*) from (select
            r... .*
            from
            "blog"."author" as r...
            where
                (r... ."name" = 'Martin'::text)) as ho_count
            ```
        """
        self._ho_mogrify = True
        return self

    def _ho_prep_count(self, *args, distinct=False):
        """Prepare a COUNT query. Returns (query, values)."""
        self._ho_query = "select"
        distinct = 'distinct' if distinct else ''
        query, values = self._ho_prep_select(*args, distinct=distinct)
        query = f'select\n  count(*) from ({query}) as ho_count'
        return query, values

    # @utils.trace
    def ho_count(self, *args, distinct:bool=False):
        """Return the number of rows that satisfy the predicate. *Executes SQL.*

        Args:
            *args: column names for the inner SELECT (useful with
                ``distinct=True``).
            distinct (bool): if ``True``, count only distinct tuples.
                Default: ``False``.

        Returns:
            int: the cardinality of the extension.

        Example:
            ho_count usage:
                ```python
                Author().ho_count()                    # total number of authors
                Author(last_name='Martin').ho_count()  # subset cardinality
                ```

        *New in version 0.18.0:* ``distinct`` parameter.
        """
        query, values = self._ho_prep_count(*args, distinct=distinct)
        return self.__execute(query, values).fetchone()['count']

    def ho_is_empty(self):
        """Return ``True`` if the extension is empty, ``False`` otherwise. *Executes SQL.*

        Returns:
            bool

        Example:
            ho_is_empty usage:
                ```python
                Author(last_name='Unknown').ho_is_empty()  # True if no such author
                ```
        """
        return self.ho_count() == 0

    # --- Async variants of executor methods ---

    async def ho_ainsert(self, *args, upsert=False) -> dict:
        """Async variant of ho_insert. *Executes SQL.*

        *New in version 0.18.0.*
        """
        query, vals = self._ho_prep_insert(*args, upsert=upsert)
        cursor = await self.__aexecute(query, vals)
        res = await cursor.fetchall() or [{}]
        return res[0]

    async def ho_aselect(self, *args,
        distinct: bool=False, order_by: Optional[str]=None,
        limit: Optional[int]=None, offset: Optional[int]=None,
        json_agg=None):
        """Async variant of ho_select. Returns a list of dicts (not a generator). *Executes SQL.*

        *New in version 0.18.0.*

        *New in version 0.18.6 (async parity):* ``json_agg`` parameter — see
        :meth:`ho_select` for its full documentation (aggregate already-set
        fkeys as JSON arrays/objects via a ``LEFT JOIN``/correlated-subquery
        + ``json_agg``/``jsonb_agg``).
        """
        if json_agg is not None:
            query, values = self._ho_prep_json_agg_select(
                *args, json_agg=json_agg, distinct=distinct,
                order_by=order_by, limit=limit, offset=offset)
            cursor = await self.__aexecute(query, values)
            return await cursor.fetchall()
        query, values, can_dedup, pk_names = self._ho_prep_select_query(
            *args, distinct=distinct, order_by=order_by, limit=limit, offset=offset)
        cursor = await self.__aexecute(query, values)
        rows = []
        seen = set()
        for elt in await cursor.fetchall():
            row = elt
            if can_dedup:
                pk_key = tuple(row[pk] for pk in pk_names)
                if pk_key in seen:
                    continue
                seen.add(pk_key)
            rows.append(row)
        return rows

    async def ho_aupdate(self, *args, update_all=False, **kwargs):
        """Async variant of ho_update. *Executes SQL.*

        *New in version 0.18.0.*
        """
        prep = self._ho_prep_update(*args, update_all=update_all, **kwargs)
        if prep is None:
            return None
        query, vals, update_args = prep
        cursor = await self.__aexecute(query, vals)
        for field_name, value in update_args.items():
            self._ho_fields[field_name].set(value)
        if args:
            return await cursor.fetchall()
        return None

    async def ho_adelete(self, *args, delete_all=False):
        """Async variant of ho_delete. *Executes SQL.*

        *New in version 0.18.0.*
        """
        query, vals = self._ho_prep_delete(*args, delete_all=delete_all)
        cursor = await self.__aexecute(query, vals)
        if args:
            return await cursor.fetchall()
        return None

    async def ho_acount(self, *args, distinct: bool=False) -> int:
        """Async variant of ho_count. *Executes SQL.*

        *New in version 0.18.0.*
        """
        query, values = self._ho_prep_count(*args, distinct=distinct)
        cursor = await self.__aexecute(query, values)
        row = await cursor.fetchone()
        return row['count']

    async def ho_ais_empty(self) -> bool:
        """Async variant of ho_is_empty. *Executes SQL.*

        *New in version 0.18.0.*
        """
        return (await self.ho_acount()) == 0

    @classmethod
    async def ho_acopy(cls, data, columns=None) -> int:
        """Async variant of :meth:`ho_copy`. *Executes SQL.*

        Requires an async connection opened with ``await model.aconnect()``.

        *New in version 0.18.12.*
        """
        obj = cls()
        obj._ho_check_writable()
        is_file = hasattr(data, 'read')
        columns = _ho_copy_columns(obj, data, columns, 'ho_acopy')
        # The checked names are Python names; COPY wants the columns'.
        cols = ', '.join(_ho_quote_ident(obj._ho_fields[c].name) for c in columns)
        aconn = cls._ho_model._aconnection

        if is_file:
            stmt = f'copy {cls._qrn} ({cols}) from stdin (format csv)'
            count = 0
            async with aconn.cursor().copy(stmt) as copy:
                for line in data:
                    await copy.write(line)
                    count += 1
            return count

        stmt = f'copy {cls._qrn} ({cols}) from stdin'
        async with aconn.cursor().copy(stmt) as copy:
            for row in data:
                await copy.write_row([row[c] for c in columns])
        return len(data)

    #@utils.trace
    def __what(self):
        """Returns the constrained fields and foreign keys.
        """
        set_fields = self.__get_set_fields()
        fields_names = [
            _ho_quote_ident(field.name)
            for field in self._ho_fields.values() if field.is_set()]
        fk_fields = []
        fk_queries = ''
        fk_values = []
        for fkey in self._ho_fkeys.values():
            fk_prep_select = fkey._fkey_prep_select()
            if fk_prep_select is not None and len(fkey.values()) and len(fk_prep_select):
                fk_values += list(fkey.values()[0])
                fk_fields += fk_prep_select[0]
                fk_queries = ["%s" for _ in range(len(fk_values))]

        return fields_names, set_fields, fk_fields, fk_queries, fk_values

    @classmethod
    def ho_description(cls):
        """Returns the description (comment) of the relation
        """
        description = cls._ho_metadata['description']
        if description:
            description = description.strip()
        return description or 'No description available'

    def ho_cast(self, qrn):
        """Narrow a relation to a descendant in the PostgreSQL inheritance hierarchy.

        The target ``qrn`` must be this relation or one that inherits from it.
        The check is performed via the Python MRO, which
        :mod:`half_orm.relation_factory` builds to mirror the PostgreSQL
        hierarchy.

        Casting narrows: ``Post().ho_cast('blog.event')`` gives the posts that
        are events. It does not widen -- an ancestor is refused, because
        returning that ancestor's own extension would answer a question nobody
        asked.

        Args:
            qrn (str): qualified relation name of the target (e.g. ``'blog.event'``).

        Returns:
            Relation: a new instance of the target class carrying the same
            field constraints and join state as ``self``.

        Raises:
            CastError: if ``qrn`` is an ancestor of this relation, or is not
                related to it by inheritance at all.
        """
        target_class = self._ho_model._import_class(qrn)
        self_ancestors   = {cls._t_fqrn for cls in type(self).__mro__       if hasattr(cls, '_t_fqrn')}
        target_ancestors = {cls._t_fqrn for cls in target_class.__mro__     if hasattr(cls, '_t_fqrn')}
        if self._t_fqrn not in target_ancestors:
            # A cast narrows to a descendant. Widening to an ancestor asked
            # PostgreSQL for the ancestor's whole extension -- every post,
            # not the posts that are events -- and raised UnknownAttributeError
            # outright when a column of the descendant was constrained. Both
            # answers are wrong, and which one you got depended on the query.
            if target_class._t_fqrn in self_ancestors:
                raise relation_errors.CastError(
                    self, qrn,
                    f"'{qrn}' is an ancestor, and a cast narrows to a "
                    "descendant. Query it directly for its own rows.")
            raise relation_errors.CastError(self, qrn)
        new = target_class(**self.__to_dict_val_comp())
        # self._ho_alias_id, not self.ho_id: the faithful translation of the
        # id(self) this replaces. Reading ho_id would propagate an alias this
        # relation had itself been cast to, which is arguably more correct --
        # a chained cast currently loses the link back to the original -- but
        # that is a change to inheritance behaviour, not to an alias scheme.
        new._ho_id_cast = self._ho_alias_id
        new._ho_join_to = self._ho_join_to
        new._ho_set_operators = self._ho_set_operators
        new._ho_neg = self._ho_neg
        new._ho_only = self._ho_only
        new._ho_union_branches = self._ho_union_branches
        new._ho_except_branches = self._ho_except_branches
        return new

    def __set__op__(self, operator=None, right=None):
        """Si l'opérateur du self est déjà défini, il faut aller modifier
        l'opérateur du right ???
        On crée un nouvel objet sans contrainte et on a left et right et opérateur
        """
        def check_fk(new, jt_list):
            """Sets the _ho_join_to dictionary for the new relation.
            """
            for fkey, rel in jt_list.items():
                if rel is self:
                    rel = new
                new._ho_join_to[fkey] = rel
        new = self(**self.__to_dict_val_comp())
        new._ho_id_cast = self._ho_id_cast
        if operator:
            new._ho_set_operators.left = self
            new._ho_set_operators.operator = operator
        dct_join = dict(self._ho_join_to)
        if right is not None:
            new._ho_set_operators.right = right
            dct_join.update(right._ho_join_to)
        check_fk(new, dct_join)
        return new

    def __and__(self, right):
        return self.__set__op__("and", right)
    def __iand__(self, right):
        self = self & right
        return self

    def __or__(self, right):
        # If either side carries FK joins (or is itself already a UNION),
        # the standard JOIN+WHERE approach would merge incompatible join
        # structures.  Fall back to a true UNION instead.
        if (self._ho_join_to or right._ho_join_to or
                self._ho_union_branches is not None or
                right._ho_union_branches is not None):
            new = self()   # unconstrained container of the same type
            new._ho_union_branches = (self, right)
            # Keep _ho_set_operators populated so ho_is_set() stays correct.
            new._ho_set_operators.left = self
            new._ho_set_operators.operator = 'or'
            new._ho_set_operators.right = right
            return new
        return self.__set__op__("or", right)

    def __ior__(self, right):
        self = self | right
        return self

    def __sub__(self, right):
        if (self._ho_join_to or right._ho_join_to or
                self._ho_union_branches is not None or
                self._ho_except_branches is not None or
                right._ho_union_branches is not None or
                right._ho_except_branches is not None):
            new = self()   # unconstrained container of the same type
            new._ho_except_branches = (self, right)
            new._ho_set_operators.left = self
            new._ho_set_operators.operator = 'and not'
            new._ho_set_operators.right = right
            return new
        return self.__set__op__("and not", right)
    def __isub__(self, right):
        self = self - right
        return self

    def __neg__(self):
        new = self.__set__op__(self._ho_set_operators.operator, self._ho_set_operators.right)
        new._ho_neg = not self._ho_neg
        return new

    def __xor__(self, right):
        return (self | right) - (self & right)
    def __ixor__(self, right):
        self = self ^ right
        return self

    def __contains__(self, right):
        if self._t_fqrn != right._t_fqrn:
            _, ls, lt = self._t_fqrn
            _, rs, rt = right._t_fqrn
            raise TypeError(
                f"'in <Relation>' requires both sides to be the same relation: "
                f"{rs}.{rt} is not {ls}.{lt}"
            )
        return (right - self).ho_is_empty()

    # Relation objects are not hashable: __eq__ executes SQL queries.
    # Using a Relation as a dict key or in a set would be meaningless.
    __hash__ = None

    def __eq__(self, right):
        if id(self) == id(right):
            return True
        return ((self - right) | (right - self)).ho_is_empty()

    def __iter__(self):
        query, values = self._ho_prep_select()
        for elt in self.__execute(query, values):
            yield elt

    def __next__(self):
        return next(self.ho_select())

def singleton(fct):
    """Decorator that enforces a singleton predicate before calling the method.

    Calls :meth:`~half_orm.relation.Relation.ho_assert_is_singleton` on
    ``self`` before executing the decorated method. Raises
    :exc:`~half_orm.relation_errors.NotASingletonError` if the predicate
    does not identify exactly one row. No database query is performed.

    Use this on any method that must operate on a single, identified row.

    Example:
        singleton decorator usage:
            ```python
            @register
            class Author(blog.get_relation_class('blog.author')):
                Fkeys = {'rfk_posts': '_reverse_fkey_blog_blog_post_author_id'}

                @singleton
                def publish(self, title: str, content: str):
                    return self.rfk_posts(title=title, content=content).ho_insert()

            Author(id=1).publish('My post', 'Content here')   # OK
            Author(last_name='Martin').publish('…', '…')      # raises NotASingletonError
            ```

    *Changed in version 0.18.0:* the check is now purely structural (no database query).
    """
    @wraps(fct)
    def wrapper(self, *args, **kwargs):
        if self._ho_is_singleton:
            return fct(self, *args, **kwargs)
        self.ho_assert_is_singleton()
        return fct(self, *args, **kwargs)
    wrapper.__is_singleton = True
    wrapper.__orig_args = inspect.getfullargspec(fct)
    return wrapper

def _ho_transaction_model(decorator, fct, self):
    """The model a @transaction / @atransaction method runs on: its instance's.

    Raises a TypeError naming the method when the first argument is not a
    Relation (a staticmethod, a classmethod or a plain function), instead of
    the AttributeError on ``_ho_model`` it used to end with.
    """
    if not isinstance(self, Relation):
        raise TypeError(
            f"@{decorator} decorates a method of a Relation subclass: "
            f"{fct.__qualname__}() got {type(self).__name__!r} as its first "
            f"argument. Use 'with Transaction(model):' outside a relation method.")
    return self._ho_model


def transaction(fct):
    """Decorator that wraps a Relation method in a database transaction.

    Every INSERT / UPDATE / DELETE executed inside the decorated method runs
    inside a single atomic unit. Commits on normal return, rolls back and
    re-raises on any exception.

    Nested ``@transaction`` calls use PostgreSQL savepoints: a failure in an
    inner method rolls back only that inner scope.

    It decorates a method of a Relation subclass: the instance (``self``)
    gives the model whose connection the transaction runs on. A staticmethod,
    a classmethod or a plain function raises ``TypeError``; outside a
    relation method, use ``with Transaction(model):``.

    Example:
        transaction decorator usage:
            ```python
            from half_orm.relation import transaction

            @register
            class Author(blog.get_relation_class('blog.author')):
                @transaction
                def publish_many(self, posts):
                    for title, content in posts:
                        self.rfk_posts(title=title, content=content).ho_insert()
            ```

    """
    @wraps(fct)
    def wrapper(self, *args, **kwargs):
        with Transaction(_ho_transaction_model('transaction', fct, self)):
            return fct(self, *args, **kwargs)
    return wrapper


def atransaction(fct):
    """Async decorator that wraps a Relation coroutine method in a database transaction.

    Async counterpart of :func:`transaction`: drives the model's async
    connection (see :class:`~half_orm.transaction.AsyncTransaction`)
    instead of the sync one. The decorated method must be a coroutine
    function and use ``ho_a*`` methods for its INSERT / UPDATE / DELETE
    operations — ``await model.aconnect()`` must have been called first.

    Nested ``@atransaction`` calls use PostgreSQL savepoints: a failure in
    an inner method rolls back only that inner scope. Like
    :func:`transaction`, it decorates a method of a Relation subclass.

    Example:
        transaction decorator usage:
            ```python
            from half_orm.relation import atransaction

            @register
            class Author(blog.get_relation_class('blog.author')):
                @atransaction
                async def apublish_many(self, posts):
                    for title, content in posts:
                        await self.rfk_posts(title=title, content=content).ho_ainsert()
            ```

    *New in version 0.18.0.*
    """
    @wraps(fct)
    async def wrapper(self, *args, **kwargs):
        async with AsyncTransaction(_ho_transaction_model('atransaction', fct, self)):
            return await fct(self, *args, **kwargs)
    return wrapper


def ho_list(*relations):
    """Combine relations into a single OR predicate, avoiding N SQL queries.

    The typical use-case is membership testing::

        members = ho_list(Author(id=1), Author(id=2), Author(id=3))
        if some_author in members:   # one query instead of three
            ...

    ``ho_list`` is equivalent to chaining ``|`` manually::

        r1 | r2 | r3 | ...

    **Set-membership semantics** — ``r in ho_list(...)`` calls
    ``Relation.__contains__``, which computes
    ``(r - ho_list(...)).ho_count() == 0``.  Two edge cases follow
    directly from set theory:

    * **∅ ⊆ S** — if *r* matches no rows (the empty set), it is
      vacuously contained in every relation: ``r in ho_list(...)``
      always returns ``True``.

    * **Unconstrained operand** — if any element of *relations* is
      unconstrained (``ho_is_set()`` returns ``False``), the OR
      absorbs all rows (the universal set).  Any ``r in ho_list(...)``
      then returns ``True``, which is almost certainly a bug at the
      call site.

    **Alternative — existence check with** ``ho_is_empty``

    When the intent is "does *r* have at least one row in common with
    this list?" rather than strict set inclusion, prefer::

        if not (r & ho_list(r1, r2, r3)).ho_is_empty():
            ...

    ``(r & union).ho_is_empty()`` computes the intersection first, so
    it returns ``False`` when *r* matches no rows — avoiding the ∅ ⊆ S
    edge case entirely.

    Args:
        *relations: one or more :class:`Relation` objects of the same table.

    Returns:
        Relation: the union predicate ``r1 | r2 | ...``.

    Raises:
        ValueError: if called with no arguments.
    """
    if not relations:
        raise ValueError("ho_list() requires at least one relation")
    return reduce(operator.or_, relations)
