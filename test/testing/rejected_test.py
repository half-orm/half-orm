#!/usr/bin/env python
# -*- coding:  utf-8 -*-

"""rejected, arejected and violated_constraint (half_orm.testing).

The unique, foreign key and NOT NULL cases use the tables of halftest. The
check, exclusion and deferred foreign key cases use a temporary table,
created for each test on the connection under test and dropped after it:
it is invisible to the other connections and to the model's metadata.
"""

from unittest import IsolatedAsyncioTestCase, TestCase

import psycopg

from half_orm.testing import arejected, rejected, violated_constraint
from half_orm.transaction import AsyncTransaction, Transaction

from ..init import halftest

CONSTRAINED = """
create temp table constrained (
    id integer primary key,
    amount integer constraint constrained_amount_check check (amount > 0),
    during int4range,
    parent integer constraint constrained_parent_fkey
        references constrained(id) deferrable initially deferred,
    constraint constrained_no_overlap exclude using gist (during with &&)
)"""
DROP = "drop table if exists pg_temp.constrained"
INSERT = "insert into pg_temp.constrained values (%s, %s, %s, %s)"
COUNT = "select count(*) as n from pg_temp.constrained"

# A last name already used by the 60 persons of halftest, a first name not.
TAKEN = dict(first_name='zz', last_name='aa', birth_date='2000-01-01')
FREE = dict(first_name='zz', last_name='zz', birth_date='2000-01-01')


class Test(TestCase):
    def setUp(self):
        self.model = halftest.model
        self.model.execute_query(DROP)
        self.model.execute_query(CONSTRAINED)
        self.model.execute_query(INSERT, (1, 1, '[1,5)', None))

    def tearDown(self):
        self.assertEqual(0, Transaction(self.model).level)
        self.assertTrue(self.model._connection.autocommit)
        self.model.execute_query(DROP)
        halftest.person_cls(last_name='zz').ho_delete()

    def count(self):
        return self.model.execute_query(COUNT).fetchone()['n']

    # Each kind

    def test_unique(self):
        with rejected(self.model, constraint='person_last_name_key', kind='unique'):
            halftest.person_cls(**TAKEN).ho_insert()

    def test_foreign_key(self):
        with rejected(self.model, constraint='post', kind='foreign_key'):
            halftest.comment_cls(post_id=-1).ho_insert()

    def test_not_null_by_kind_and_column(self):
        with rejected(self.model, kind='not_null', column='birth_date'):
            halftest.person_cls(first_name='zz', last_name='zz').ho_insert()

    def test_check(self):
        with rejected(self.model, constraint='constrained_amount_check', kind='check'):
            self.model.execute_query(INSERT, (2, 0, None, None))

    def test_exclusion(self):
        with rejected(self.model, constraint='constrained_no_overlap', kind='exclusion'):
            self.model.execute_query(INSERT, (2, 1, '[3,8)', None))

    def test_deferred_foreign_key_is_checked_at_the_end_of_the_block(self):
        with rejected(self.model, constraint='constrained_parent_fkey'):
            self.model.execute_query(INSERT, (2, 1, None, 99))

    def test_the_deferred_mode_is_restored_after_the_block(self):
        with Transaction(self.model):
            with rejected(self.model, kind='check'):
                self.model.execute_query(INSERT, (2, 0, None, None))
            # Still deferred: the orphan is accepted until the COMMIT.
            self.model.execute_query(INSERT, (3, 1, None, 99))
            self.model.execute_query(INSERT, (99, 1, None, None))
        self.assertEqual(3, self.count())

    # Failures

    def test_another_constraint_fails_with_both_names(self):
        with self.assertRaises(AssertionError) as cm:
            with rejected(self.model, constraint='post'):
                halftest.person_cls(**TAKEN).ho_insert()
        self.assertEqual(
            "rejected by person_last_name_key (unique), expected constraint='post'",
            str(cm.exception))
        self.assertIsInstance(cm.exception.__cause__, psycopg.errors.UniqueViolation)

    def test_another_kind_fails(self):
        with self.assertRaises(AssertionError) as cm:
            with rejected(self.model, kind='check'):
                halftest.comment_cls(post_id=-1).ho_insert()
        self.assertEqual(
            "rejected by post (foreign_key), expected kind='check'", str(cm.exception))

    def test_another_column_fails(self):
        with self.assertRaises(AssertionError) as cm:
            with rejected(self.model, kind='not_null', column='first_name'):
                halftest.person_cls(first_name='zz', last_name='zz').ho_insert()
        self.assertEqual(
            "rejected by an unnamed constraint (not_null, column birth_date), "
            "expected kind='not_null', column='first_name'",
            str(cm.exception))

    def test_a_block_that_goes_through_fails_and_is_undone(self):
        with self.assertRaises(AssertionError) as cm:
            with rejected(self.model, kind='unique'):
                halftest.person_cls(**FREE).ho_insert()
        self.assertEqual("not rejected, expected kind='unique'", str(cm.exception))
        self.assertEqual(0, halftest.person_cls(last_name='zz').ho_count())

    def test_another_exception_propagates(self):
        with self.assertRaises(KeyError):
            with rejected(self.model, kind='unique'):
                raise KeyError('x')

    def test_a_database_error_that_is_not_a_refusal_propagates(self):
        with self.assertRaises(psycopg.errors.DivisionByZero):
            with rejected(self.model, kind='check'):
                self.model.execute_query('select 1/0')

    def test_criteria_are_required(self):
        with self.assertRaises(ValueError):
            with rejected(self.model):
                pass

    def test_unknown_kind(self):
        with self.assertRaises(ValueError):
            with rejected(self.model, kind='primary_key'):
                pass

    # Inside an enclosing transaction

    def test_the_enclosing_transaction_goes_on_after_the_refusal(self):
        with Transaction(self.model):
            self.model.execute_query(INSERT, (2, 1, None, None))
            with rejected(self.model, constraint='constrained_amount_check'):
                self.model.execute_query(INSERT, (3, 0, None, None))
            self.model.execute_query(INSERT, (4, 1, None, None))
            self.assertEqual(1, Transaction(self.model).level)
        self.assertEqual(3, self.count())

    def test_the_failed_block_is_undone_inside_a_transaction_too(self):
        with Transaction(self.model):
            with self.assertRaises(AssertionError):
                with rejected(self.model, kind='check'):
                    self.model.execute_query(INSERT, (2, 1, None, None))
            self.assertEqual(1, self.count())

    # violated_constraint

    def test_violated_constraint(self):
        with self.assertRaises(psycopg.IntegrityError) as cm:
            halftest.person_cls(**TAKEN).ho_insert()
        self.assertEqual(('unique', 'person_last_name_key'), violated_constraint(cm.exception))

    def test_violated_constraint_of_not_null_has_no_name(self):
        with self.assertRaises(psycopg.IntegrityError) as cm:
            halftest.person_cls(first_name='zz', last_name='zz').ho_insert()
        self.assertEqual(('not_null', None), violated_constraint(cm.exception))

    def test_violated_constraint_of_another_error(self):
        self.assertIsNone(violated_constraint(ValueError('x')))


class ATest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.model = halftest.model
        await self.model.aconnect()
        await self.model.aexecute_query(DROP)
        await self.model.aexecute_query(CONSTRAINED)
        await self.model.aexecute_query(INSERT, (1, 1, '[1,5)', None))

    async def asyncTearDown(self):
        self.assertEqual(0, AsyncTransaction(self.model).level)
        self.assertTrue(self.model._aconnection.autocommit)
        await self.model.aexecute_query(DROP)
        await halftest.person_cls(last_name='zz').ho_adelete()

    async def count(self):
        cursor = await self.model.aexecute_query(COUNT)
        return (await cursor.fetchone())['n']

    async def test_unique(self):
        async with arejected(self.model, constraint='person_last_name_key', kind='unique'):
            await halftest.person_cls(**TAKEN).ho_ainsert()

    async def test_foreign_key(self):
        async with arejected(self.model, constraint='post', kind='foreign_key'):
            await halftest.comment_cls(post_id=-1).ho_ainsert()

    async def test_not_null_by_kind_and_column(self):
        async with arejected(self.model, kind='not_null', column='birth_date'):
            await halftest.person_cls(first_name='zz', last_name='zz').ho_ainsert()

    async def test_check(self):
        async with arejected(self.model, constraint='constrained_amount_check', kind='check'):
            await self.model.aexecute_query(INSERT, (2, 0, None, None))

    async def test_exclusion(self):
        async with arejected(self.model, constraint='constrained_no_overlap', kind='exclusion'):
            await self.model.aexecute_query(INSERT, (2, 1, '[3,8)', None))

    async def test_deferred_foreign_key_is_checked_at_the_end_of_the_block(self):
        async with arejected(self.model, constraint='constrained_parent_fkey'):
            await self.model.aexecute_query(INSERT, (2, 1, None, 99))

    async def test_another_constraint_fails_with_both_names(self):
        with self.assertRaises(AssertionError) as cm:
            async with arejected(self.model, constraint='post'):
                await halftest.person_cls(**TAKEN).ho_ainsert()
        self.assertEqual(
            "rejected by person_last_name_key (unique), expected constraint='post'",
            str(cm.exception))

    async def test_a_block_that_goes_through_fails_and_is_undone(self):
        with self.assertRaises(AssertionError) as cm:
            async with arejected(self.model, kind='unique'):
                await halftest.person_cls(**FREE).ho_ainsert()
        self.assertEqual("not rejected, expected kind='unique'", str(cm.exception))
        self.assertEqual(0, await halftest.person_cls(last_name='zz').ho_acount())

    async def test_another_exception_propagates(self):
        with self.assertRaises(KeyError):
            async with arejected(self.model, kind='unique'):
                raise KeyError('x')

    async def test_a_database_error_that_is_not_a_refusal_propagates(self):
        with self.assertRaises(psycopg.errors.DivisionByZero):
            async with arejected(self.model, kind='check'):
                await self.model.aexecute_query('select 1/0')

    async def test_criteria_are_required(self):
        with self.assertRaises(ValueError):
            async with arejected(self.model):
                pass

    async def test_the_enclosing_transaction_goes_on_after_the_refusal(self):
        async with AsyncTransaction(self.model):
            await self.model.aexecute_query(INSERT, (2, 1, None, None))
            async with arejected(self.model, constraint='constrained_amount_check'):
                await self.model.aexecute_query(INSERT, (3, 0, None, None))
            await self.model.aexecute_query(INSERT, (4, 1, None, None))
            self.assertEqual(1, AsyncTransaction(self.model).level)
        self.assertEqual(3, await self.count())

    async def test_violated_constraint(self):
        with self.assertRaises(psycopg.IntegrityError) as cm:
            await halftest.comment_cls(post_id=-1).ho_ainsert()
        self.assertEqual(('foreign_key', 'post'), violated_constraint(cm.exception))
