#!/usr/bin/env python
# -*- coding:  utf-8 -*-

"""rollback and arollback (half_orm.testing), and the private methods of
Transaction / AsyncTransaction they rest on."""

from unittest import IsolatedAsyncioTestCase, TestCase

from half_orm.testing import arejected, arollback, rejected, rollback
from half_orm.transaction import AsyncTransaction, Transaction

from ..init import halftest

ZZ = dict(first_name='zz', last_name='zz', birth_date='2000-01-01')
ZY = dict(first_name='zz', last_name='zy', birth_date='2000-01-01')
TAKEN = dict(first_name='zz', last_name='aa', birth_date='2000-01-01')


def zz():
    "The persons the tests write."
    return halftest.person_cls(first_name='zz')


class Test(TestCase):
    def setUp(self):
        self.model = halftest.model
        self.calls = []

    def tearDown(self):
        self.assertEqual(0, Transaction(self.model).level)
        self.assertTrue(self.model._connection.autocommit)
        zz().ho_delete()

    def mark(self, tag):
        return lambda: self.calls.append(tag)

    def test_rows_written_are_gone(self):
        with rollback(self.model):
            halftest.person_cls(**ZZ).ho_insert()
            self.assertEqual(1, zz().ho_count())
        self.assertEqual(0, zz().ho_count())

    def test_a_nested_transaction_that_commits_is_rolled_back_too(self):
        with rollback(self.model):
            with Transaction(self.model):
                halftest.person_cls(**ZZ).ho_insert()
            self.assertEqual(1, Transaction(self.model).level)
        self.assertEqual(0, zz().ho_count())

    def test_an_exception_rolls_back_the_savepoint_of_the_code_under_test(self):
        with rollback(self.model):
            halftest.person_cls(**ZZ).ho_insert()
            with self.assertRaises(KeyError):
                with Transaction(self.model):
                    halftest.person_cls(**ZY).ho_insert()
                    raise KeyError('x')
            self.assertEqual(1, zz().ho_count())

    def test_after_commit_never_runs_and_is_listed(self):
        callback = self.mark('commit')
        with rollback(self.model) as tx:
            Transaction(self.model).after_commit(callback)
            with Transaction(self.model):
                Transaction(self.model).after_commit(self.mark('released'))
            with self.assertRaises(KeyError):
                with Transaction(self.model):
                    Transaction(self.model).after_commit(self.mark('dropped'))
                    raise KeyError('x')
            self.assertEqual(2, len(tx.after_commit))
            self.assertIs(callback, tx.after_commit[0])
        self.assertEqual([], self.calls)
        tx.after_commit[1]()
        self.assertEqual(['released'], self.calls)

    def test_after_rollback_runs(self):
        with rollback(self.model):
            Transaction(self.model).after_rollback(self.mark('rollback'))
        self.assertEqual(['rollback'], self.calls)

    def test_an_exception_in_the_test_rolls_back_and_propagates(self):
        with self.assertRaises(KeyError):
            with rollback(self.model):
                halftest.person_cls(**ZZ).ho_insert()
                raise KeyError('x')
        self.assertEqual(0, zz().ho_count())

    def test_refused_inside_an_open_transaction(self):
        with Transaction(self.model):
            halftest.person_cls(**ZZ).ho_insert()
            with self.assertRaises(RuntimeError):
                with rollback(self.model):
                    pass
            self.assertEqual(1, Transaction(self.model).level)
        self.assertEqual(1, zz().ho_count())

    def test_with_rejected(self):
        with rollback(self.model):
            halftest.person_cls(**ZZ).ho_insert()
            with rejected(self.model, constraint='person_last_name_key'):
                halftest.person_cls(**TAKEN).ho_insert()
            halftest.person_cls(**ZY).ho_insert()
            self.assertEqual(2, zz().ho_count())
        self.assertEqual(0, zz().ho_count())

    def test_the_next_transaction_commits(self):
        with rollback(self.model):
            pass
        with Transaction(self.model):
            halftest.person_cls(**ZZ).ho_insert()
        self.assertEqual(1, zz().ho_count())

    def test_rollback_on_exit_outside_a_transaction(self):
        with self.assertRaises(RuntimeError):
            Transaction(self.model)._rollback_on_exit()


class ATest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.model = halftest.model
        await self.model.aconnect()
        self.calls = []

    async def asyncTearDown(self):
        self.assertEqual(0, AsyncTransaction(self.model).level)
        self.assertTrue(self.model._aconnection.autocommit)
        await zz().ho_adelete()

    def mark(self, tag):
        return lambda: self.calls.append(tag)

    async def test_rows_written_are_gone(self):
        async with arollback(self.model):
            await halftest.person_cls(**ZZ).ho_ainsert()
            self.assertEqual(1, await zz().ho_acount())
        self.assertEqual(0, await zz().ho_acount())

    async def test_a_nested_transaction_that_commits_is_rolled_back_too(self):
        async with arollback(self.model):
            async with AsyncTransaction(self.model):
                await halftest.person_cls(**ZZ).ho_ainsert()
        self.assertEqual(0, await zz().ho_acount())

    async def test_after_commit_never_runs_and_is_listed(self):
        callback = self.mark('commit')
        async with arollback(self.model) as tx:
            await AsyncTransaction(self.model).after_commit(callback)
            self.assertEqual([callback], tx.after_commit)
        self.assertEqual([], self.calls)
        self.assertEqual([callback], tx.after_commit)

    async def test_after_rollback_runs(self):
        async with arollback(self.model):
            await AsyncTransaction(self.model).after_rollback(self.mark('rollback'))
        self.assertEqual(['rollback'], self.calls)

    async def test_an_exception_in_the_test_rolls_back_and_propagates(self):
        with self.assertRaises(KeyError):
            async with arollback(self.model):
                await halftest.person_cls(**ZZ).ho_ainsert()
                raise KeyError('x')
        self.assertEqual(0, await zz().ho_acount())

    async def test_refused_inside_an_open_transaction(self):
        async with AsyncTransaction(self.model):
            with self.assertRaises(RuntimeError):
                async with arollback(self.model):
                    pass
            self.assertEqual(1, AsyncTransaction(self.model).level)

    async def test_with_arejected(self):
        async with arollback(self.model):
            await halftest.person_cls(**ZZ).ho_ainsert()
            async with arejected(self.model, constraint='person_last_name_key'):
                await halftest.person_cls(**TAKEN).ho_ainsert()
            await halftest.person_cls(**ZY).ho_ainsert()
            self.assertEqual(2, await zz().ho_acount())
        self.assertEqual(0, await zz().ho_acount())

    async def test_the_next_transaction_commits(self):
        async with arollback(self.model):
            pass
        async with AsyncTransaction(self.model):
            await halftest.person_cls(**ZZ).ho_ainsert()
        self.assertEqual(1, await zz().ho_acount())

    async def test_rollback_on_exit_outside_a_transaction(self):
        with self.assertRaises(RuntimeError):
            AsyncTransaction(self.model)._rollback_on_exit()
