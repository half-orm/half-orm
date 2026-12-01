# -*- coding: utf-8 -*-
# pylint: disable=protected-access

"""Foreign key navigation and JOIN composition for halfORM relations.

:class:`FKey` instances are created automatically by the relation factory for
every foreign key declared in the database schema — both direct FKs and reverse
FKs. They are exposed as attributes on relation instances and used in two ways:

* **Call** the attribute to navigate to the related relation (``post.fk_author()``).
* **``.set(rel)``** to add a JOIN condition on the owning relation.
"""

from half_orm.pg_meta import normalize_fqrn, normalize_qrn, quote_ident, unquote_ident
from half_orm import utils

def _would_create_cycle(from_rel, to_rel):
    """Return True if adding from_rel → to_rel would create a cycle in _ho_join_to."""
    target_id = id(from_rel)
    visited = set()
    stack = [to_rel]
    while stack:
        rel = stack.pop()
        if id(rel) == target_id:
            return True
        if id(rel) in visited:
            continue
        visited.add(id(rel))
        stack.extend(rel._ho_join_to.values())
    return False


class FKey:
    """A foreign key attribute on a :class:`~half_orm.relation.Relation`.

    FK attributes are exposed automatically on every relation class — both
    direct FKs (``fk_<constraint name>``) and reverse FKs (``rfk_...``).
    Give them friendly names via the ``Fkeys`` class attribute:

    ```python
    @register
    class Post(blog.get_relation_class('blog.post')):
        Fkeys = {
            'fk_author':    'post_author_id_fkey',
            'rfk_comments': '_reverse_fkey_blog_blog_comment_post_id',
        }
    ```

    A direct FK carries the constraint name PostgreSQL gave it. A reverse FK
    has no constraint of its own, so one is built from the referencing side:
    ``_reverse_fkey_<database>_<schema>_<table>_<field>``. The database name
    is part of it, which is why ``blog`` appears twice above -- the database
    and the schema happen to share a name. It is not a typo, and dropping the
    component yields a name no relation answers to.

    Use a FK attribute in two ways:

    * **Call it** (``post.fk_author()``) to navigate: returns the related
      relation restricted to rows linked to the current predicate.
    * **``.set(rel)``** to add a JOIN condition on the owning relation.

    Print any relation instance to discover FK names.
    """

    def __init__(self,
                 fk_name, relation, fk_sfqrn,
                 fk_names=None, fields=None, confupdtype=None, confdeltype=None,
                 is_reverse=False, is_singleton=False):
        self.__relation = relation
        self.__to_relation = None
        self.__name = fk_name
        self.__is_set = False
        self.__is_reverse = is_reverse
        self.__is_singleton = is_singleton
        self.__fk_names = fk_names or []
        self.__fk_from = None
        self.__fk_to = None
        self.__confupdtype = confupdtype
        self.__confdeltype = confdeltype
        self.__fk_fqrn = fk_sfqrn
        self.__fields_names = fields
        # Unquoted first: navigating a key hands the reverse one names that
        # are already quoted. Then quoted properly, a bare pair of quotes
        # leaving a quote inside the name free to close the identifier.
        self.__fields = [quote_ident(unquote_ident(name)) for name in fields]

    def __get_rel(self, fqtn):
        """Returns the relation class referenced by fqtn.
        First try model._import_class fallback to model.get_relation_class on ImportError.
        """
        return self.__relation._ho_model._import_class(fqtn)

    def __call__(self, __cast__=None, **kwargs):
        """Navigate to the related relation, restricted to linked rows.

        Returns a new predicate on the related table whose extension is
        limited to rows that are linked to the current predicate's
        extension via this foreign key. Additional ``kwargs`` are passed
        as extra constraints on the returned relation.

        Args:
            **kwargs: optional constraints forwarded to the related
                relation's constructor.

        Returns:
            Relation: a new predicate on the related table.

        Example:
            Navigate to the related relation:
                ```python
                post   = Post(id=1)
                author = post.fk_author()        # author of post 1

                # with extra constraint
                posts  = Author(last_name='Martin').rfk_posts(content=('is not', NULL))
                ```

        """
        f_relation = self.__get_rel(__cast__ or normalize_qrn(self.__fk_fqrn))(**kwargs)
        rev_fkey_name = f'_reverse_{f_relation.ho_id}'
        f_relation._ho_fkeys[rev_fkey_name] = FKey(
            rev_fkey_name,
            f_relation,
            f_relation._t_fqrn, self.__fields, self.__fk_names,
            is_reverse=True)
        f_relation._ho_fkeys[rev_fkey_name].set(self.__relation)
        return f_relation

    def values(self):
        # fk_names are database names; ho_select takes Python ones.
        to_relation = self.__to_relation
        return [list(elt.values())
                for elt in to_relation.ho_select(*to_relation._ho_py_names(self.__fk_names))]

    def set(self, ho_to_rel=None, **kwargs):
        """Bind this foreign key to a relation, adding a JOIN condition.

        After calling ``.set(...)``, queries on the owning relation
        automatically include a JOIN against the related table filtered by
        the given constraints.

        Three calling forms — no import of the related class required:

        - ``.set()`` — joins all rows (tautological predicate).
        - ``.set(field=value, ...)`` — joins with constraints, instantiating
          the related class internally.
        - ``.set(rel)`` — joins against an already-built
          :class:`~half_orm.relation.Relation` instance.

        Args:
            ho_to_rel (Relation | None): an existing relation to join against.
                Mutually exclusive with ``**kwargs``.
            **kwargs: field constraints forwarded to the related class
                constructor. Ignored when ``ho_to_rel`` is provided.

        Returns:
            self — for chaining.

        Raises:
            RuntimeError: if ``ho_to_rel`` is not a :class:`~half_orm.relation.Relation` instance.
            RuntimeError: if ``ho_to_rel`` and ``**kwargs`` are both provided.
            RuntimeError: if setting this FK would create a cycle in the join graph.

        Example:
            Without importing the related class:
                ```python
                post = Post()
                post.fk_author.set()                            # all authors
                post.fk_author.set(last_name=('like', 'Mar%')) # filtered
                ```

            With an existing relation:
                ```python
                post = Post()
                post.fk_author.set(Author(last_name=('like', 'Mar%')))
                # equivalent to: Author(last_name=('like', 'Mar%')).rfk_posts().ho_count()
                ```

        *New in version 0.18.6:* raises ``RuntimeError`` if setting this FK would create a cycle in the join graph.
        """
        # pylint: disable=import-outside-toplevel
        from half_orm.relation import Relation

        if ho_to_rel is not None and kwargs:
            raise RuntimeError("FKey.set: cannot pass both a Relation and keyword arguments")
        if ho_to_rel is None:
            __to = self.__get_rel(normalize_qrn(self.__fk_fqrn))(**kwargs)
        else:
            __to = ho_to_rel
        if not issubclass(__to.__class__, Relation):
            raise RuntimeError("Fkey.set excepts an argument of type Relation")
        from_ = self.__relation
        if _would_create_cycle(from_, __to):
            raise RuntimeError(
                f"FKey cycle detected: {from_._qrn} → {__to._qrn} closes a loop in the join chain.")
        self.__to_relation = __to
        self.__fk_from = from_
        self.__fk_to = __to
        self.__is_set = __to.ho_is_set()
        from_._ho_join_to[self] = __to
        return self

    def is_set(self):
        """Return if the foreign key is set (boolean)."""
        return self.__is_set

    @property
    def confupdtype(self):
        "on update configuration"
        return self.__confupdtype

    @property
    def confdeltype(self):
        "on delete configuration"
        return self.__confdeltype

    #@utils.trace
    def _join_query(self, orig_rel):
        """Returns the join_query, join_values of a foreign key.
        fkey interface: frel, from_, __to, fields, fk_names
        """
        from_ = self.__fk_from
        __to = self.__fk_to
        orig_rel_id = f'r{orig_rel.ho_id}'
        to_id = f'r{__to.ho_id}'
        from_id = f'r{from_.ho_id}'
        if __to._qrn == orig_rel._qrn:
            to_id = orig_rel_id
        if from_._qrn == orig_rel._qrn:
            from_id = orig_rel_id
        from_fields = (f'{from_id}.{name}' for name in self.__fields)
        # Quoted here: the names read from the catalog arrive bare, and
        # went into the join condition as they were.
        to_fields = (f'{to_id}.{quote_ident(unquote_ident(name))}'
                     for name in self.__fk_names)
        bounds = " and ".join(
            [f'{a} = {b}' for a, b in zip(to_fields, from_fields)])
        return f"({bounds})"

    #@utils.trace
    def _fkey_prep_select(self):
        if not self.__is_set:
            return None
        return (self.__fields,
                self.__fk_to._ho_prep_select(*self.__fk_to._ho_py_names(self.fk_names)))

    @property
    def name(self):
        "Returns the internal name of the foreign key"
        return self.__name

    @property
    def is_reverse(self):
        "Returns True if this is a reverse (one-to-many) foreign key."
        return self.__is_reverse

    @property
    def is_singleton(self):
        "Returns True if this reverse FK is one-to-one (FK columns are UNIQUE or PK)."
        return self.__is_singleton

    @property
    def remote(self):
        "Returns the fqtn of the foreign table and if the link is reverse"
        return {'fqtn': self()._t_fqrn[1:], 'reverse': self.__is_reverse}

    @property
    def fk_names(self):
        """Returns the names of the fields composing the foreign key in the foreign table."""
        return self.__fk_names

    @property
    def names(self):
        "Returns the names of the fields composing the foreign key in the table"
        return self.__fields_names

    def __repr__(self):
        """Representation of a foreign key
        """
        fields = list(self.__fields)
        fields = f"({', '.join(fields)})"
        repr_ = f"- {self.__name}: {fields}\n ↳ {normalize_fqrn(self.__fk_fqrn)}({', '.join(self.fk_names)})"
        if self.__is_set:
            repr_value = str(self.__fk_to)
            res = []
            for line in repr_value.split('\n'):
                res.append(f'     {line}')
            res = '\n'.join(res)
            repr_ = f'{repr_}\n{res}'
        return repr_
