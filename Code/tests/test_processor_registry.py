#!/usr/local/autopkg/python
#
# Copyright 2026 Elliot Jordan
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

"""Tests for the name -> processor class registry that backs add_processor()
and get_processor()."""

import inspect
import os
import tempfile
import textwrap
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import autopkglib
from autopkglib import Processor


class DummyProcessor(Processor):
    input_variables = {}
    output_variables = {}

    def main(self):
        pass


class TestProcessorRegistry(unittest.TestCase):
    def _register(self, name):
        """Register DummyProcessor under name, cleaning up both containers."""
        self.addCleanup(self._unregister, name)
        autopkglib.add_processor(name, DummyProcessor)

    def _unregister(self, name):
        autopkglib._PROCESSORS.pop(name, None)
        if name in autopkglib._PROCESSOR_NAMES:
            autopkglib._PROCESSOR_NAMES.remove(name)

    def test_add_processor_does_not_shadow_autopkglib_module_globals(self):
        """A recipe-supplied processor named `os` must not replace autopkglib's
        own `os` module reference, which would break autopkglib itself for the
        rest of the process."""
        self._register("os")

        self.assertIs(autopkglib.os, os)
        self.assertIs(autopkglib._PROCESSORS["os"], DummyProcessor)

    def test_add_processor_does_not_shadow_autopkglib_api_names(self):
        """Same for autopkglib's own API names."""
        self._register("Processor")

        # Identity comparison against the imported Processor won't do: the test
        # suite loads autopkglib under more than one module identity, so the
        # base class is not a singleton across the run.
        self.assertIsNot(autopkglib.Processor, DummyProcessor)
        self.assertEqual(autopkglib.Processor.__name__, "Processor")
        self.assertIs(autopkglib._PROCESSORS["Processor"], DummyProcessor)

    def test_add_processor_records_the_name(self):
        self._register("SomeSharedProcessor")

        self.assertIn("SomeSharedProcessor", autopkglib.processor_names())

    def test_get_processor_raises_key_error_for_unknown_name(self):
        """AutoPackager.verify() converts this KeyError into the
        "Unknown processor" error; don't soften it."""
        with self.assertRaises(KeyError):
            autopkglib.get_processor("NoSuchProcessorAnywhere")

    def test_core_processor_names_remain_importable_from_package(self):
        """Third-party shared processors do `from autopkglib import URLGetter`,
        so every core name must stay bound to its class at the package root."""
        for name in autopkglib.core_processor_names():
            with self.subTest(processor=name):
                attr = getattr(autopkglib, name)
                self.assertFalse(inspect.ismodule(attr))
                self.assertTrue(inspect.isclass(attr))


class TestCoreProcessorShadowing(unittest.TestCase):
    """A file next to a recipe must not replace a core processor: trust info skips
    core names, so it would run unverified. Shared processors referred to by recipe
    identifier are hashed, and may share a core processor's name."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.marker = os.path.join(self.tmp, "module_code_ran")
        self.core_class = autopkglib._PROCESSORS["URLDownloader"]
        self.addCleanup(autopkglib.reset_processor_registry)

    def _write_processor(self, directory, name, origin=""):
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, f"{name}.py"), "w") as f:
            f.write(textwrap.dedent(f"""\
                    open({self.marker!r}, "w").close()
                    from autopkglib import Processor
                    class {name}(Processor):
                        ORIGIN = {origin!r}
                        input_variables = {{}}
                        output_variables = {{}}
                        def main(self):
                            pass
                    """))

    def _recipe_in(self, directory, parents=()):
        return {
            "RECIPE_PATH": os.path.join(directory, "Test.recipe"),
            "PARENT_RECIPES": [os.path.join(p, "Parent.recipe") for p in parents],
        }

    def test_recipe_dir_file_with_core_name_is_refused_before_it_runs(self):
        self._write_processor(self.tmp, "URLDownloader")

        with self.assertRaises(autopkglib.AutoPackagerLoadError):
            autopkglib.get_processor("URLDownloader", recipe=self._recipe_in(self.tmp))

        self.assertFalse(os.path.exists(self.marker))
        self.assertIs(autopkglib._PROCESSORS["URLDownloader"], self.core_class)

    def test_parent_dir_file_with_core_name_is_refused(self):
        parent = os.path.join(self.tmp, "parent")
        self._write_processor(parent, "URLDownloader")
        child = os.path.join(self.tmp, "child")
        os.makedirs(child)

        with self.assertRaises(autopkglib.AutoPackagerLoadError):
            autopkglib.get_processor(
                "URLDownloader", recipe=self._recipe_in(child, [parent])
            )

        self.assertFalse(os.path.exists(self.marker))
        self.assertIs(autopkglib._PROCESSORS["URLDownloader"], self.core_class)

    def test_qualified_core_name_loads_until_the_registry_is_reset(self):
        shared = os.path.join(self.tmp, "shared")
        self._write_processor(shared, "URLDownloader", origin="shared")

        with (
            patch.object(
                autopkglib,
                "resolve_shared_processor_recipe_path",
                return_value=os.path.join(shared, "Shared.recipe"),
            ),
            patch.object(autopkglib, "valid_recipe_file", return_value=True),
        ):
            loaded = autopkglib.get_processor(
                "com.example.shared/URLDownloader",
                recipe=self._recipe_in(self.tmp),
                env={"RECIPE_SEARCH_DIRS": [self.tmp]},
            )

        self.assertEqual(loaded.ORIGIN, "shared")

        autopkglib.reset_processor_registry()

        self.assertIs(autopkglib.get_processor("URLDownloader"), self.core_class)

    def test_reset_drops_recipe_processors_and_keeps_core(self):
        autopkglib.add_processor("LeftoverProcessor", DummyProcessor)

        autopkglib.reset_processor_registry()

        self.assertNotIn("LeftoverProcessor", autopkglib._PROCESSORS)
        self.assertNotIn("LeftoverProcessor", autopkglib.processor_names())
        self.assertEqual(
            autopkglib.processor_names(), autopkglib.core_processor_names()
        )
        self.assertIs(autopkglib._PROCESSORS["URLDownloader"], self.core_class)
        with self.assertRaises(KeyError):
            autopkglib.get_processor("LeftoverProcessor")

    def test_the_refused_file_does_not_leak_into_a_later_lookup(self):
        self._write_processor(self.tmp, "URLDownloader")
        with self.assertRaises(autopkglib.AutoPackagerLoadError):
            autopkglib.get_processor("URLDownloader", recipe=self._recipe_in(self.tmp))

        self.assertIs(autopkglib.get_processor("URLDownloader"), self.core_class)

    def test_a_custom_processor_with_a_new_name_still_loads(self):
        self._write_processor(self.tmp, "CustomProcessor", origin="custom")

        loaded = autopkglib.get_processor(
            "CustomProcessor", recipe=self._recipe_in(self.tmp)
        )

        self.assertEqual(loaded.ORIGIN, "custom")
        self.assertTrue(os.path.exists(self.marker))

    def test_the_reason_reaches_the_recipe_error(self):
        """AutoPackager.verify() wraps load errors; the operator must still see
        why the processor was refused."""
        parent = os.path.join(self.tmp, "parent")
        self._write_processor(parent, "URLDownloader")
        recipe = {
            **self._recipe_in(os.path.join(self.tmp, "child"), [parent]),
            "Identifier": "com.example.child",
            "Input": {},
            "Process": [{"Processor": "URLDownloader", "Arguments": {}}],
        }
        packager = autopkglib.AutoPackager(
            SimpleNamespace(verbose=0), {"CACHE_DIR": self.tmp, "GITHUB_TOKEN": ""}
        )

        with self.assertRaises(autopkglib.AutoPackagerError) as ctx:
            packager.verify(recipe)

        self.assertIn(
            "would replace the core processor 'URLDownloader'", str(ctx.exception)
        )
        self.assertFalse(os.path.exists(self.marker))
        self.assertIs(autopkglib._PROCESSORS["URLDownloader"], self.core_class)


if __name__ == "__main__":
    unittest.main()
