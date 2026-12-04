"""Relation.ho_model: the public, read-only model of a relation (#56)."""

from unittest import TestCase

from ..init import halftest, model
from half_orm import relation_errors


class Test(TestCase):
    def test_on_the_class(self):
        "a relation class gives its model"
        self.assertIs(halftest.post_cls.ho_model, model)

    def test_on_an_instance(self):
        "an instance gives the model of its class"
        self.assertIs(halftest.post_cls().ho_model, model)
        self.assertIs(halftest.gaston.ho_model, model)

    def test_same_as_internal(self):
        "ho_model is the model half_orm uses itself"
        self.assertIs(halftest.post_cls.ho_model, halftest.post_cls._ho_model)

    def test_subclass(self):
        "a subclass of a relation class gives the same model"
        class Post(halftest.post_cls):
            def trending(self):
                return self.ho_model.execute_query('select 1 as one')
        self.assertIs(Post.ho_model, model)
        self.assertEqual(Post().trending().fetchone()['one'], 1)

    def test_set_operation(self):
        "the result of a set operation gives the model"
        Post = halftest.post_cls
        self.assertIs((Post(title='a') | Post(title='b')).ho_model, model)

    def test_read_only_on_an_instance(self):
        "ho_model cannot be assigned on an instance"
        post = halftest.post_cls()
        with self.assertRaises(AttributeError):
            post.ho_model = None
        self.assertIs(post.ho_model, model)

    def test_read_only_on_a_frozen_instance(self):
        "a frozen instance refuses the assignment too"
        post = halftest.post_cls()
        post.ho_freeze()
        with self.assertRaises((AttributeError, relation_errors.IsFrozenError)):
            post.ho_model = None
        self.assertIs(post.ho_model, model)
