#!/usr/bin/env python
#-*- coding:  utf-8 -*-

"""None means "not provided" in every method (#57).

A predicate field at None adds no constraint, ho_insert leaves the column
out (its DEFAULT applies), ho_update leaves it unchanged. NULL is written
with the half_orm.null.NULL sentinel. An ho_update with nothing to write
says so at DEBUG level.
"""

from unittest import TestCase
from datetime import date

from half_orm.null import NULL

from ..init import halftest

PERSON = {
    'last_name': 'Prunelle', 'first_name': 'Leon', 'birth_date': date.today()
}


class Test(TestCase):
    def setUp(self):
        self.person_cls = halftest.person_cls
        self.person = self.person_cls(**PERSON)
        self.person.ho_insert()

    def tearDown(self):
        self.person_cls(**PERSON).ho_delete()

    def motto(self):
        return self.person_cls(**PERSON).ho_get('motto')['motto']

    def test_predicate_none_adds_no_constraint(self):
        self.assertEqual(
            self.person_cls(motto=None).ho_count(), self.person_cls().ho_count())

    def test_insert_none_lets_default_apply(self):
        self.assertEqual(self.motto(), '')

    def test_update_none_leaves_column_unchanged(self):
        self.person_cls(**PERSON).ho_update(motto='Hm')
        self.person_cls(**PERSON).ho_update(motto=None)
        self.assertEqual(self.motto(), 'Hm')

    def test_update_null_writes_null(self):
        self.person_cls(**PERSON).ho_update(motto=NULL)
        self.assertIsNone(self.motto())

    def test_update_all_none_logs_debug(self):
        with self.assertLogs('half_orm.relation', level='DEBUG') as logs:
            result = self.person_cls(**PERSON).ho_update(motto=None)
        self.assertIsNone(result)
        self.assertEqual(len(logs.output), 1)
        self.assertIn('nothing to update', logs.output[0])
        self.assertIn('every value is None: motto', logs.output[0])

    def test_update_no_value_logs_debug(self):
        with self.assertLogs('half_orm.relation', level='DEBUG') as logs:
            self.person_cls(**PERSON).ho_update()
        self.assertIn('no value given', logs.output[0])
