"""Select declared cases before graph expansion and keep diagnostics out of gates."""

from __future__ import annotations

from dataclasses import dataclass
import re

from .identity import canonical, digest_text


@dataclass(frozen=True)
class Selection:
    tags: tuple = ()
    features: tuple = ()
    feature_set: str | None = None
    batch: str | None = None
    acceptance_id: str | None = None

    def resolve(self, parsed, plan, diagnostics):
        chosen = list(parsed.plans[plan])
        where = parsed.document.locate(f"/plans/{plan}")

        def refuse(message):
            diagnostics.add("select.invalid", message, where)
            diagnostics.raise_if_any()

        selectors = [self.tags, self.features, self.feature_set, self.batch or self.acceptance_id]
        if sum(bool(s) for s in selectors) != 1:
            refuse("Select one of --tag, --feature, --feature-set or --batch.")
        if self.batch or self.acceptance_id:
            if not self.acceptance_id or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", self.acceptance_id):
                refuse("Set one --acceptance-id shared by every batch.")
            if not re.fullmatch(r"[1-9][0-9]{0,6}/[1-9][0-9]{0,6}", self.batch or ""):
                refuse("Use --batch K/N with a positive index and count.")
            index, count = map(int, self.batch.split("/"))
            if not index <= count <= len(chosen):
                refuse("Use a batch index up to N and no more batches than declared cases.")
            # A variant matrix remains intact. Only distinct cases are partitioned.
            return chosen[index - 1::count], {
                "index": index, "count": count, "id": self.acceptance_id,
                "scope": digest_text(canonical([parsed.document.digest, plan, chosen, count])),
            }

        if self.tags:
            selected = set()
            for tag in self.tags:
                matches = {name for name in chosen if tag in parsed.cases[name].raw.get("tags", [])}
                if not matches:
                    refuse(f"No case in {plan!r} has tag {tag!r}.")
                selected.update(matches)
        else:
            wanted = self.features
            if self.feature_set:
                wanted = parsed.feature_sets.get(self.feature_set)
                if not wanted:
                    refuse(f"Unknown or empty feature set {self.feature_set!r}.")
            selected = set()
            for feature in wanted:
                definition = parsed.features.get(feature)
                if not definition:
                    refuse(f"Unknown feature {feature!r}.")
                selected.update(definition["cases"])
            if selected.difference(chosen):
                refuse(f"Select a plan containing every case of the requested features. See {plan!r}.")
        return [name for name in chosen if name in selected], None


def options(cases, tags=None, features=None, feature_set=None, batch=None, acceptance_id=None):
    if not any((tags, features, feature_set, batch, acceptance_id)):
        return cases
    if cases:
        from ..storage import ForgeError
        raise ForgeError("Use --case separately from tag, feature or batch selection.")
    return Selection(tuple(tags or ()), tuple(features or ()), feature_set, batch, acceptance_id)


def original_cases(selection):
    batch = selection.get("batch")
    if batch:
        return Selection(batch=f"{batch['index']}/{batch['count']}", acceptance_id=batch["id"])
    return selection["cases"] if selection.get("partial") else None
