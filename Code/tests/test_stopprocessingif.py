#!/usr/local/autopkg/python
#
# Copyright 2025 Elliot Jordan
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import sys
import unittest
from copy import deepcopy
from unittest.mock import MagicMock, patch

from autopkglib import ProcessorError
from autopkglib.StopProcessingIf import StopProcessingIf

try:
    import moof.foundation  # noqa: F401

    HAVE_MOOF = True
except ImportError:
    HAVE_MOOF = False

TEST_PREDICATE = "version == '1.0'"


class TestStopProcessingIf(unittest.TestCase):
    """Test class for StopProcessingIf Processor."""

    def setUp(self):
        self.env = {"predicate": TEST_PREDICATE}
        self.processor = StopProcessingIf(env=deepcopy(self.env))
        self.module = sys.modules[StopProcessingIf.__module__]
        is_mac = patch.object(self.module, "is_mac", return_value=True)
        is_mac.start()
        self.addCleanup(is_mac.stop)

    def test_predicate_evaluates_as_true_when_true(self):
        """Returns True and calls output() when the predicate evaluates to True."""
        mock_predicate = MagicMock()
        mock_predicate.evaluateWithObject_.return_value = True

        with patch.object(self.module, "NSPredicate", create=True) as mock_ns:
            mock_ns.predicateWithFormat_.return_value = mock_predicate
            with patch.object(self.processor, "output") as mock_output:
                result = self.processor.predicate_evaluates_as_true(TEST_PREDICATE)

        self.assertTrue(result)
        mock_output.assert_called_once()
        call_args = mock_output.call_args[0][0]
        self.assertIn(TEST_PREDICATE, call_args)

    def test_predicate_evaluates_as_true_when_false(self):
        """Returns False when the predicate evaluates to False."""
        mock_predicate = MagicMock()
        mock_predicate.evaluateWithObject_.return_value = False

        with patch.object(self.module, "NSPredicate", create=True) as mock_ns:
            mock_ns.predicateWithFormat_.return_value = mock_predicate
            result = self.processor.predicate_evaluates_as_true(TEST_PREDICATE)

        self.assertFalse(result)

    def test_predicate_evaluates_as_true_raises_processor_error(self):
        """Raises ProcessorError when NSPredicate raises an exception."""
        with patch.object(self.module, "NSPredicate", create=True) as mock_ns:
            mock_ns.predicateWithFormat_.side_effect = ValueError("bad predicate")
            with self.assertRaises(ProcessorError) as ctx:
                self.processor.predicate_evaluates_as_true(TEST_PREDICATE)

        self.assertIn(TEST_PREDICATE, str(ctx.exception))
        self.assertIn("bad predicate", str(ctx.exception))

    def test_main_sets_stop_processing_recipe_env_var(self):
        """main() sets stop_processing_recipe to True when predicate is True."""
        mock_predicate = MagicMock()
        mock_predicate.evaluateWithObject_.return_value = True

        with patch.object(self.module, "NSPredicate", create=True) as mock_ns:
            mock_ns.predicateWithFormat_.return_value = mock_predicate
            self.processor.main()

        self.assertTrue(self.processor.env["stop_processing_recipe"])

    def test_main_with_false_predicate(self):
        """main() sets stop_processing_recipe to False when predicate is False."""
        mock_predicate = MagicMock()
        mock_predicate.evaluateWithObject_.return_value = False

        with patch.object(self.module, "NSPredicate", create=True) as mock_ns:
            mock_ns.predicateWithFormat_.return_value = mock_predicate
            self.processor.main()

        self.assertFalse(self.processor.env["stop_processing_recipe"])


class TestWithoutFoundation(unittest.TestCase):
    """Predicates are evaluated by moof where there is no Foundation."""

    def setUp(self):
        self.processor = StopProcessingIf(env={})
        module = sys.modules[StopProcessingIf.__module__]
        is_mac = patch.object(module, "is_mac", return_value=False)
        is_mac.start()
        self.addCleanup(is_mac.stop)

    def stops(self, predicate, **env):
        self.processor.env = {"predicate": predicate, **env}
        self.processor.main()
        return self.processor.env["stop_processing_recipe"]

    def test_missing_library(self):
        with patch.dict(sys.modules, {"moof": None, "moof.foundation": None}):
            with self.assertRaisesRegex(ProcessorError, "needs the 'moof'"):
                self.stops("TRUEPREDICATE")

    @unittest.skipUnless(HAVE_MOOF, "moof is required")
    def test_predicates(self):
        """These are from recipes, and the results are NSPredicate's."""
        for predicate, env, expected in (
            ("TRUEPREDICATE", {}, True),
            ("download_changed == False", {"download_changed": False}, True),
            ("download_changed == FALSE\n", {"download_changed": True}, False),
            ("download_changed == False", {"download_changed": "False"}, False),
            ("download_changed == False", {}, False),
            ('version == "" OR version == "None" ', {"version": ""}, True),
            ('"1.2" != "1.3"', {}, True),
            ("(KEY == nil) OR (KEY.length == 0)", {}, True),
            ("(KEY == nil) OR (KEY.length == 0)", {"KEY": "a"}, False),
            ('NOT (version BEGINSWITH "2")', {"version": "26.1"}, False),
            ("15.0 < 15", {}, False),
        ):
            with self.subTest(predicate, env=env):
                self.assertIs(self.stops(predicate, **env), expected)

    @unittest.skipUnless(HAVE_MOOF, "moof is required")
    def test_errors(self):
        for predicate, env in (
            ("1.2.3 == 1.2.3", {}),
            ("%UPDATE_PREDICATE% == 1", {}),
            ('version BEGINSWITH "2"', {"version": 2}),
        ):
            with self.subTest(predicate):
                with self.assertRaisesRegex(ProcessorError, "Predicate error for"):
                    self.stops(predicate, **env)

    @unittest.skipUnless(HAVE_MOOF, "moof is required")
    def test_other_variables_can_hold_anything(self):
        env = {"download_changed": False, "other": object()}
        self.assertTrue(self.stops("download_changed == False", **env))


if __name__ == "__main__":
    unittest.main()
