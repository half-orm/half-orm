# Quick reference

The tasks [Learn halfORM in half an hour](../half-an-hour.md) goes through, one
line each. `model` is the connection to the database, `Rel` a relation class,
`rel` an instance of it. Where each goes in an application, and what not to do
out of habit from another ORM: [Good practices](../good-practices.md).

| Goal | Code |
|------|------|
| Connect | `model = `[`Model('dbname')`](model.md#half_orm.model.Model) |
| Get a relation class | `Rel = `[`model.get_relation_class('schema.table')`](model.md#half_orm.model.Model.get_relation_class) |
| Tautological predicate (whole table) | `rel = Rel()` |
| Specialise a predicate | `rel = Rel(field=val, ...)` |
| Cardinality of the extension | [`rel.ho_count()`](relation.md#half_orm.relation.Relation.ho_count) |
| Enumerate the extension | [`rel.ho_select('col1', 'col2')`](relation.md#half_orm.relation.Relation.ho_select) |
| Add a row | [`Rel(col=val).ho_insert()`](relation.md#half_orm.relation.Relation.ho_insert) |
| Update the extension | [`Rel(pred).ho_update(col=new_val)`](relation.md#half_orm.relation.Relation.ho_update) |
| Delete the extension | [`Rel(pred).ho_delete()`](relation.md#half_orm.relation.Relation.ho_delete) |
| Assert singleton predicate (no DB) | [`Rel(pk=val).ho_assert_is_singleton()`](relation.md#half_orm.relation.Relation.ho_assert_is_singleton) |
| Compose into related table | [`rel.fk_attr()`](fkey.md#half_orm.fkey.FKey.__call__) |
| Compose via join | [`rel.fk_attr.set(Relation∣fields)`](fkey.md#half_orm.fkey.FKey.set) |
| Aggregate related extension | [`rel.ho_select(json_agg={'fk_attr': ['col', ...]})`](relation.md#half_orm.relation.Relation.ho_select) |
| Disjunction / conjunction / difference / negation / XOR | `a ∣ b`, `a & b`, `a - b`, `-a`, `a ^ b` |
| Atomic operations | [`with Transaction(model):`](transaction.md#half_orm.transaction.Transaction) |
| SQL NULL (`None` means "not provided": no constraint, column left out or unchanged) | `from half_orm.null import NULL` |
| Inspect generated SQL | `model.sql_trace = True` |
