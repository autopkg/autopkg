#!/usr/local/autopkg/python
#
# Copyright 2013 Greg Neagle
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

"""See docstring for StopProcessingIf class"""

from autopkglib import Processor, ProcessorError, is_mac, log_err

if is_mac():
    try:
        from Foundation import NSPredicate
    except ImportError:
        log_err("WARNING: Failed 'from Foundation import NSPredicate' in " + __name__)

__all__ = ["StopProcessingIf"]


class StopProcessingIf(Processor):
    """Sets a variable to tell AutoPackager to stop processing a recipe if a
    predicate comparison evaluates to true."""

    description = __doc__
    lifecycle = {"introduced": "0.1.0"}
    input_variables = {
        "predicate": {
            "required": True,
            "description": (
                "NSPredicate-style comparison against an environment key. See "
                "https://developer.apple.com/library/archive/documentation/"
                "Cocoa/Conceptual/Predicates/Articles/pSyntax.html"
            ),
        }
    }
    output_variables = {
        "stop_processing_recipe": {
            "description": "Boolean. Should we stop processing the recipe?"
        }
    }

    def predicate_evaluates_as_true(self, predicate_string):
        """Evaluates predicate against our environment dictionary"""
        if not is_mac():
            result = self.evaluate_without_foundation(predicate_string)
            self.output(f"({predicate_string}) is {result}")
            return result

        try:
            predicate = NSPredicate.predicateWithFormat_(predicate_string)
        except Exception as err:
            raise ProcessorError(f"Predicate error for '{predicate_string}': {err}")

        result = predicate.evaluateWithObject_(self.env)
        self.output(f"({predicate_string}) is {result}")
        return result

    def evaluate_without_foundation(self, predicate_string: str) -> bool:
        """Evaluates the predicate with moof, which has NSPredicate for other systems."""
        try:
            from moof.foundation import NSPredicate
        except ImportError as err:
            raise ProcessorError(
                "Evaluating predicates on this platform needs the 'moof' Python "
                f"library ({err})."
            ) from err

        # Other variables can hold objects that moof cannot read, and it would refuse them.
        used = {key: self.env[key] for key in self.env if key in predicate_string}
        try:
            predicate = NSPredicate.predicate_with_format(predicate_string)
            return predicate.evaluate_with_object(used)
        except Exception as err:
            raise ProcessorError(
                f"Predicate error for '{predicate_string}': {err}"
            ) from err

    def main(self) -> None:
        self.env["stop_processing_recipe"] = self.predicate_evaluates_as_true(
            self.env["predicate"]
        )


if __name__ == "__main__":
    PROCESSOR = StopProcessingIf()
    PROCESSOR.execute_shell()
