# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``agents.create`` advertises the installation's agent types, not an open string.

Measured on glue#76, 2026-11-22: the assistant sent ``"Customer support"`` and was refused
``agent.specialisation_not_found`` **66 times in one run**, 200 model calls spent, no agent
published. oaf-api#573 had recorded the same shape earlier that day at 92 refusals.

**Why oaf-api#573 did not fix it.** That change enumerated the ids in oaf-api's published
OpenAPI document, reasoning that the model only sees the field through the published document.
True of a direct HTTP caller; the assistant is not one. It reads *this* manifest's
``input_schema``, a separate hand-written artifact in this repository, and the tool body is a
passthrough. So the API document's enum never reached the model.

**The list is owned by oaf-api** (``oaf_api/m06_agents/specialisations.py``), copied once into
that repository's ``m06_agents/types.py`` for the OpenAPI enum with an equality control, and
this is a **third copy in a different repository with no guard across the boundary** -- oaf-box
cannot import oaf-api. What makes a drift recoverable rather than fatal is oaf-api#574: the
refusal now carries ``details.accepted``, so an assistant holding a stale list is told what
exists instead of guessing again. That is a mitigation and not a guard, and it is stated here so
the next reader does not assume one exists."""

import json
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator

MANIFEST = Path(__file__).resolve().parents[2] / "src/oaf_box/assistant_tools/oaf-extension.json"
SHIPPED = ("tooling", "reasoning", "conversational", "data_extractor", "coding")


def _create_schema() -> dict:
    tools = json.loads(MANIFEST.read_text())["tools"]
    return next(t for t in tools if t["name"] == "agents.create")["input_schema"]


class TheAdvertisedSpecialisations(unittest.TestCase):
    def test_the_enum_matches_this_repositorys_copy_of_the_ids(self) -> None:
        """Equality and order between the manifest and the tuple above -- **both of which live
        here.**

        So this does NOT catch oaf-api adding a sixth specialisation: it compares two copies in this
        repository, and a round caught an earlier version of this docstring claiming "a quiet
        addition or removal on either side fails here", which is false and contradicted this
        module's own paragraph about there being no cross-repository guard. What it does catch is
        the manifest and this file drifting apart, which is a change somebody makes here.
        """
        schema = _create_schema()
        self.assertEqual(
            tuple(schema["properties"]["specialisation"]["enum"]),
            SHIPPED,
            "the advertised ids are not the shipped ones; the list is owned by"
            " oaf_api/m06_agents/specialisations.py",
        )

    def test_a_shipped_id_validates_an_invention_does_not_and_omission_still_does(self) -> None:
        """Three shapes with a real validator, and the third is the one that matters.

        Omission is the assistant's own recovery path -- in its words, *"Specialisation was refused;
        I'll create it without one"*. **A change that made the field required would break that
        recovery, and this is what catches it.**

        An earlier version of this docstring also claimed that putting ``null`` in the enum while
        the type stayed ``string`` would break the recovery and escape every other assertion. A
        round showed both halves false: omission stays valid either way, ``null`` stays invalid
        because of the type, and the equality test above would fail on the changed enum. The real
        shape of that regression is oaf-api#573's, where the enum sat beside a nullable ``anyOf``
        and an explicit ``null`` became invalid -- which is why `null` is deliberately absent here
        and omission is what the recovery uses.
        """
        validator = Draft202012Validator(_create_schema())
        for good in SHIPPED:
            self.assertEqual(
                list(validator.iter_errors({"name": "A", "specialisation": good})), [], good
            )
        self.assertTrue(
            list(validator.iter_errors({"name": "A", "specialisation": "Customer support"})),
            "the invented value measured on glue#76 is still accepted",
        )
        self.assertEqual(
            list(validator.iter_errors({"name": "A"})), [], "omission is the recovery path"
        )

    def test_specialisation_is_not_required(self) -> None:
        """Said separately from the shapes above, because `required` is where a reader looks."""
        self.assertNotIn("specialisation", _create_schema()["required"])


class TheBoxRefusesItBeforeCalling(unittest.TestCase):
    """Through the box's own ``schemas.violation``, which is what the executor calls.

    ``assistant_tools/executor.py`` and ``library/runner.py`` already validate a tool's input
    against its ``input_schema`` before the call, so the enum does not merely document the accepted
    ids -- it stops the invented value **in the box**, with no round trip to the API at all. The 66
    refusals measured on glue#76 were 66 API calls; with this schema they are none.

    **And it checks ``applicable`` explicitly**, because ``violation`` answers ``UNCHECKABLE`` for a
    schema it cannot apply, and the executor treats that as a different case from a violation. A
    change that made this schema unapplicable would turn local validation off for this tool while
    every assertion about the enum's contents still passed -- strictly worse than the open string
    this replaces.
    """

    def test_the_invented_value_is_a_violation_and_the_schema_stays_applicable(self) -> None:
        from oaf_box import schemas

        schema = _create_schema()
        self.assertTrue(schemas.applicable(schema), "the enum made the schema unapplicable")
        self.assertEqual(
            schemas.violation(schema, {"name": "A", "specialisation": "Customer support"}),
            "enum",
            "the value measured on glue#76 is not refused in the box",
        )
        self.assertIsNone(schemas.violation(schema, {"name": "A", "specialisation": "coding"}))
        self.assertIsNone(schemas.violation(schema, {"name": "A"}), "omission must stay valid")
        self.assertNotEqual(schemas.violation(schema, {"name": "A"}), schemas.UNCHECKABLE)


if __name__ == "__main__":
    # **At the end of the file, and that is not cosmetic.** This block used to sit above
    # ``TheBoxRefusesItBeforeCalling``, so ``python <this file>`` ran the three tests defined before
    # it and exited -- the runtime-validation test, the one that proves the box refuses the value,
    # was silently not run. pytest imports the whole module first and was unaffected, which is
    # exactly why nobody would have noticed. A round found it.
    unittest.main()
