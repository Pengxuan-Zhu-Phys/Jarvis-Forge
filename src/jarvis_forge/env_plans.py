"""Plan environments: choose apps, join the package requests and show what would change.

A preview and an installation use the same planner. It reads recipes, receipts
and the profile record, and it lets the native backend solve the packages. It
never installs, runs a project check or selects an environment.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from packaging.version import InvalidVersion, Version

from . import app_dependencies, build_apps, build_catalog, build_checks, builds
from . import env_instances as instances, env_recipes, env_requests, unified_profiles as profiles
from .build_names import app_name
from .storage import ForgeError, fingerprint, read_json

BUILD, REPLACE = 1, 1000  # What a choice costs: a new build, or the files of a healthy app.


def _rank(version):
    try:
        return (1, Version(str(version)))
    except InvalidVersion:
        return (0, Version("0"))


def _same(first, second):
    """Compare parameter values; a saved record and YAML can differ in type only."""
    def plain(value):
        return str(value).lower() if isinstance(value, bool) else str(value)

    return plain(first) == plain(second)


@dataclass
class Choice:
    """One way to provide an app: an installed output, or a recipe that Forge would build."""

    name: str
    version: str
    cost: int = 0
    manifest: dict | None = None
    document: dict | None = None
    enabled: bool = False
    source: Path | None = None
    node: dict | None = None
    bundle: dict | None = None
    reason: str | None = None

    @property
    def artifact_id(self):
        return self.manifest["artifact_id"] if self.manifest else None

    @property
    def outputs(self):
        return self.node["config"].get("outputs", {}) if self.node else {self.manifest["output"]: {}}

    def label(self):
        return self.name if self.node is not None and not self.outputs else f"{self.name} {self.version}"


@dataclass
class Need:
    """One reason why an app takes part, with the names from the environment down to it."""

    name: str
    path: tuple
    version: str | None = None
    parameters: dict = field(default_factory=dict)
    consumer: dict | None = None
    alias: str | None = None
    artifact_id: str | None = None
    built: str | None = None

    @property
    def requested(self):
        return self.consumer is None and self.artifact_id is None


@dataclass
class Target:
    """One environment of a command: the accepted recipe, its source and the installed record."""

    recipe: object
    source: dict
    record: dict | None = None
    upgrade: bool = False


@dataclass
class Plan:
    target: Target
    action: str
    reason: str | None
    choices: dict = field(default_factory=dict)
    rows: list = field(default_factory=list)
    packages: list = field(default_factory=list)
    released: list = field(default_factory=list)
    reselected: list = field(default_factory=list)
    request: object = None
    edges: dict = field(default_factory=dict)

    @property
    def name(self):
        return self.target.recipe.name

    @property
    def builds(self):
        return [row for row in self.rows if row["action"] not in {"reuse", "enable"} and not row.get("prepared_by")]

    def report(self):
        return {
            "name": self.name, "action": self.action, "reason": self.reason,
            "source": {key: self.target.source.get(key) for key in ("kind", "path", "revision")},
            "packages": [{key: row[key] for key in ("request", "action", "required_by")} for row in self.packages],
            "released": self.released,
            "apps": [{**{key: row.get(key) for key in ("name", "version", "action", "reason", "artifact_id")},
                      "required_by": self.edges.get(row["name"], [])} for row in self.rows],
        }


def _own_recipes(profile, name):
    """The build recipes of one app that this profile keeps."""
    return sorted((profile.root / "src").glob(name + "-*/build.yaml"))


def fetch_recipes(base, profile, targets):
    """Refresh the build catalog once if a requested app is unknown here. The caller holds no lock."""
    present = {row["name"] for row in build_apps.registered(profile)}
    pending, seen, updated = [app["name"] for target in targets for app in target.recipe.apps], set(), False
    while pending:
        name = pending.pop(0)
        if name in seen:
            continue
        seen.add(name)
        paths = _own_recipes(profile, name)
        found = build_catalog.resolve(base, name, missing_ok=True, local_workspaces=False)
        if not found and not paths and name not in present and not updated:
            build_catalog.update(base)
            updated, found = True, build_catalog.resolve(base, name, missing_ok=True, local_workspaces=False)
        for path in filter(None, [*paths, found]):
            node = builds.load(path, home=base)
            pending += [build_apps.required(base, node, alias, named=True)[1]
                        for alias, requirement in node["config"].get("requires", {}).items() if not requirement.get("artifact")]


class Planner:
    """Every environment of one command sees the same inventory and the builds planned before it."""

    def __init__(self, base, profile, *, catalog=None):
        self.base, self.profile, self.catalog = base, profile, catalog
        self.data = profiles.record(profile) if catalog is None else None
        self.excluded = {}
        self.expected = {}
        self.verified, self.apps, self.cards, self.offers, self.prepared, self.problems = {}, {}, {}, {}, {}, []

    # --- what can provide an app ------------------------------------------

    def installed(self, name):
        """Healthy outputs of this profile that Forge manages itself."""
        if self.catalog is not None:
            return []
        if name not in self.apps:
            self.apps[name] = found = []
            for row in build_apps.registered(self.profile):
                if row["name"] != name or row.get("external"):
                    continue
                try:
                    manifest = builds.artifact(self.base, row["artifact_id"], _verified=self.verified)
                    document = app_dependencies.load(self.base, manifest)
                except ForgeError:
                    continue
                found.append(Choice(name, manifest["version"], manifest=manifest, document=document,
                                    enabled=bool(row.get("enabled"))))
            found.sort(key=lambda choice: _rank(choice.version), reverse=True)
        return self.apps[name]

    def _recipes(self, name):
        """Recipes by name: the copies in this profile first, then the verified catalog."""
        if self.catalog is not None:
            loaded = self.catalog.get(name)
            return ([(builds._declared_version(loaded["config"]), loaded)] if loaded else []), None
        if name not in self.cards:
            found, missing = {}, None
            paths = _own_recipes(self.profile, name)
            try:
                paths.append(build_catalog.resolve(self.base, name, local_workspaces=False))
            except ForgeError as exc:
                missing = exc
            for path in paths:
                loaded = builds.load(path, home=self.base)
                if app_name(loaded["config"]["id"]) == name:
                    found.setdefault(builds._declared_version(loaded["config"]), loaded)
            self.cards[name] = sorted(found.items(), key=lambda row: _rank(row[0]), reverse=True), missing
        return self.cards[name]

    def recipes(self, need):
        """Recipes with the parameters that this need asks for."""
        standard = need.consumer["parameters"].get("cxx_standard") if need.consumer else None
        key = (need.name, fingerprint([need.parameters, standard]))
        if key not in self.offers:
            self.offers[key] = list(self._offers(need, standard))
        return self.offers[key]

    def _offers(self, need, standard):
        rows, _ = self._recipes(need.name)
        registered = build_apps.registered(self.profile) if self.catalog is None else []
        external = {row["version"]: row["workspace"] for row in registered
                    if row["name"] == need.name and row.get("external")}
        healthy = {choice.version for choice in self.installed(need.name)}
        for version, loaded in rows:
            known = loaded["config"].get("parameters", {})
            saved = {}
            if loaded.get("workspace"):
                saved = read_json(Path(loaded["workspace"]) / "metadata.json").get("parameters") or {}
            wanted = need.parameters if standard is None else {"cxx_standard": standard}
            explicit = {key: value for key, value in {**saved, **wanted}.items() if key in known}
            node = {**loaded, "parameters": {**known, **explicit}, "explicit": explicit}
            choice = Choice(need.name, version, cost=REPLACE if version in healthy else BUILD,
                            source=Path(loaded["path"]), node=node)
            if unknown := sorted(set(need.parameters) - set(known)):
                choice.reason = (f"{need.name} has no setting {', '.join(unknown)}. "
                                 f"Available: {', '.join(sorted(known)) or 'none'}.")
            elif version in external:
                choice.reason = (f"{need.name} {version} is registered from your directory {external[version]}. "
                                 "Environments use apps that Forge manages.")
            elif before := self.prepared.get((need.name, version)):
                choice.cost = 0
                if before["parameters"] != node["parameters"]:
                    choice.reason = f"Environment {before['environment']} needs {need.name} {version} with other settings."
            elif not choice.outputs:
                choice.bundle = bundle_record(self.base, self.profile, loaded.get("workspace"), node)
                choice.cost = 0 if choice.bundle else BUILD
            yield choice

    def options(self, need, bound, upgrade):
        """Candidates in the order of preference. Only a requested app looks for newer versions."""
        ready = sorted(self.installed(need.name), key=lambda choice: (choice.artifact_id not in bound, not choice.enabled))
        if upgrade and need.requested:
            yield from sorted([*ready, *self.recipes(need)], key=lambda choice: _rank(choice.version), reverse=True)
            return
        yield from ready
        yield from self.recipes(need)  # Looking for a recipe can read the catalog, so installed apps go first.

    # --- do they fit together ---------------------------------------------

    def refuse(self, choice, need):
        """Say why one candidate does not answer one need, or return None."""
        if choice.reason:
            return choice.reason
        if need.artifact_id:
            if choice.artifact_id != need.artifact_id:
                return f"{need.path[-2]} was built with {need.built}, not with {choice.label()}."
            return None
        if need.consumer:
            found = build_checks.requirement(need.consumer, need.alias, producer=choice.node, manifest=choice.manifest)
            return found[0][0] if found else None
        if not choice.outputs:
            if need.version:
                return f"{choice.name} only installs packages and has no version of its own. Request it by name."
            if not any(step["uses"] == "apt.install" for step in choice.node["ordered"]):
                return f"The recipe {choice.name} provides neither an app nor packages that an environment can load."
        elif "installation" not in choice.outputs and len(choice.outputs) > 1:
            return f"The recipe {choice.name} has several outputs ({', '.join(sorted(choice.outputs))}) and no main one."
        if need.version and choice.version != need.version:
            return f"{choice.label()} does not match the requested version {need.version}."
        if choice.document:
            built = choice.document.get("inputs", {}).get("parameters", {})
            for key, value in need.parameters.items():
                if key not in built or not _same(built[key], value):
                    return f"{choice.label()} was built with {key}={built.get(key)}; {value} is requested."
        return None

    def needs(self, choice, path):
        """What one candidate brings along."""
        if choice.document:
            return [Need(app_name(row["app"]), (*path, f"{app_name(row['app'])} {row['version']}"),
                         artifact_id=row["artifact_id"], built=f"{app_name(row['app'])} {row['version']}")
                    for row in choice.document["apps"]]
        found = []
        for alias, requirement in choice.node["config"].get("requires", {}).items():
            if self.catalog is not None:
                reference = requirement.get("build", requirement.get("workflow"))
                if requirement.get("artifact") or not reference or not build_catalog.is_app_reference(reference):
                    raise ForgeError(f"Official build {choice.name} must require a catalog app for {alias}.")
                name = build_apps.split(reference)[0]
                found.append(Need(name, (*path, name), consumer=choice.node, alias=alias))
                continue
            if requirement.get("artifact"):
                manifest = read_json(app_dependencies.receipt_path(self.base, requirement["artifact"]))
                label = f"{app_name(manifest['build_id'])} {manifest['version']}"
                found.append(Need(app_name(manifest["build_id"]), (*path, label), artifact_id=manifest["artifact_id"], built=label))
                continue
            name = build_apps.required(self.base, choice.node, alias, named=True)[1]
            found.append(Need(name, (*path, name), consumer=choice.node, alias=alias))
        return found

    def solve(self, target):
        """Find one set of apps that holds together, with as few new builds as possible."""
        recipe, record = target.recipe, target.record
        roots = [Need(app["name"], (recipe.name, app["name"]), version=app["version"], parameters=app["set"])
                 for app in recipe.apps]
        bound = {row["artifact_id"] for row in record["resolved"]["apps"]} if record else set()
        pinned = {}
        if record and not target.upgrade and record["source"].get("request") == recipe.identity:
            # The same request keeps its versions; another version is a decision of the user.
            pinned = {row["name"]: row["version"] for row in record["resolved"]["apps"]}
        if self.expected:
            pinned.update({name: choice.version for name, choice in self.expected.items()})
        search = _Search(self, set(recipe.exclude), bound, target.upgrade, pinned)
        search.excluded = self.excluded.get(recipe.name, set())
        # An upgrade may build what is newer. A new binding first looks for a set without any build.
        for budget in (REPLACE - 1, 10**9) if target.upgrade else (*range(12), REPLACE - 1, 10**9):
            search.notes, search.limited = {}, False
            found = search.run({}, roots, budget)
            if found is not None:
                return found, search.edges(found, recipe)
            if not search.limited:
                break
        self.problems += search.explain()
        return None, {}

    # --- one environment ---------------------------------------------------

    def plan(self, target):
        """Choose the apps of one environment and collect what stops it."""
        recipe, record = target.recipe, target.record
        same = record is not None and record["source"].get("request") == recipe.identity
        if same and not target.upgrade:
            damage = instances.problems(self.base, self.profile, recipe.name, verified=self.verified)
            if not damage and record["source"]["sha256"] == recipe.digest:
                return Plan(target, "reuse", "The installed environment already meets this recipe.",
                            *self._bound(record), edges=self._record_edges(record))
        else:
            damage = []
        choices, edges = self.solve(target)
        if choices is None:
            return None
        request = env_requests.Request(
            recipe.name, apps={name: choice.artifact_id for name, choice in choices.items() if choice.outputs},
            sources={name: choice.source for name, choice in choices.items() if choice.source},
            parameters={name: choice.node["explicit"] for name, choice in choices.items() if choice.node})
        rows = self._rows(recipe, choices, request)
        plan = Plan(target, "install", None, choices, rows, request=request, edges=edges)
        plan.packages = self._requests(plan)
        if record:
            plan.released = self._released(record, plan)
            plan.action, plan.reason = self._difference(target, record, plan, damage, same)
        for row in plan.builds:
            self.prepared.setdefault((row["name"], row["version"]), {
                "environment": recipe.name, "parameters": row["node"]["parameters"], "specs": _specs(row["node"])})
        return plan

    def _rows(self, recipe, choices, request):
        """List the apps, what they need first. Recipes go through the checks of every build."""
        rows, seen = [], set()

        def add(row):
            if row["name"] not in seen:
                seen.add(row["name"])
                if (before := self.prepared.get((row["name"], row["version"]))) and row["action"] not in {"reuse", "enable"}:
                    row = {**row, "prepared_by": before["environment"], "action": "reuse",
                           "reason": f"Built for {before['environment']}."}
                rows.append(row)

        def visit(name):
            if name in seen:
                return
            choice = choices[name]
            if choice.document:
                for row in choice.document["apps"]:
                    visit(app_name(row["app"]))
                add({"name": name, "version": choice.version, "action": "reuse", "reason": None,
                     "artifact_id": choice.artifact_id, "node": None})
                return
            found = build_apps._plan(self.base, self.profile, choice.source, problems, parameters=choice.node["explicit"])
            for row in found[:-1]:
                visit(row["name"]) if row["node"] is None else add(row)
            last = found[-1]
            add({**last, "action": "reuse", "reason": None} if choice.bundle else last)

        with env_requests.requested_by(request):
            for app in recipe.apps:
                problems = []
                try:
                    visit(app["name"])
                except ForgeError as exc:
                    problems.append(build_checks.failure((app["name"],), exc))
                for item in problems:
                    item.path = (recipe.name, *item.path)
                self.problems += problems
        return rows

    def _requests(self, plan):
        """Every native request of this environment with the names that ask for it."""
        found = {}
        direct = env_recipes.packages(plan.target.recipe, self.data["backend"])
        solve = set(direct)
        for spec in direct:
            found.setdefault(spec, []).append(plan.name)
        for row in plan.rows:
            if row.get("node") is None or row["action"] == "reuse" and not plan.choices[row["name"]].bundle:
                continue
            for spec in _specs(row["node"]):
                found.setdefault(spec, []).append(row["name"])
                if row["action"] != "reuse":
                    solve.add(spec)
        return [{"request": spec, "action": "reuse", "required_by": list(dict.fromkeys(names)),
                 "direct": spec in direct, "solve": spec in solve} for spec, names in found.items()]

    def _bound(self, record):
        rows = [{"name": row["name"], "version": row["version"], "action": "reuse", "reason": None,
                 "artifact_id": row["artifact_id"], "node": None} for row in record["resolved"]["apps"]]
        rows += [{"name": row["name"], "version": None, "action": "reuse", "reason": None, "artifact_id": None, "node": None}
                 for row in record["resolved"]["bundles"]]
        packages = [{"request": row["request"], "action": "reuse", "required_by": [record["name"]], "direct": True,
                     "solve": False}
                    for row in record["resolved"]["packages"]["requests"]]
        return {}, rows, packages

    @staticmethod
    def _record_edges(record):
        names = {row["artifact_id"]: row["name"] for row in record["resolved"]["apps"]}
        edges = {row["name"]: [record["name"]] for row in [*record["resolved"]["apps"], *record["resolved"]["bundles"]]
                 if row.get("root", True)}
        for row in record["resolved"]["apps"]:
            for key in row["requires"]:
                edges.setdefault(names.get(key, key), []).append(row["name"])
        return edges

    @staticmethod
    def _released(record, plan):
        kept = {choice.artifact_id for choice in plan.choices.values()}
        names = {row["name"] for row in plan.rows}
        found = [{"kind": "app", "name": row["name"], "version": row["version"]}
                 for row in record["resolved"]["apps"] if row["artifact_id"] not in kept]
        found += [{"kind": "app", "name": row["name"], "version": None}
                  for row in record["resolved"]["bundles"] if row["name"] not in names]
        direct = {row["request"] for row in plan.packages if row["direct"]}
        return found + [{"kind": "package", "name": row["request"], "version": None}
                        for row in record["resolved"]["packages"]["requests"] if row["request"] not in direct]

    def _difference(self, target, record, plan, damage, same):
        """Name the environment action after what the user will see change."""
        known = {row["artifact_id"] for row in record["resolved"]["apps"]}
        changed = [f"{choice.label()}" for choice in plan.choices.values()
                   if choice.outputs and choice.artifact_id not in known]
        if not same:
            reason = "The recipe asks for other software or variables."
        elif damage:
            reason = damage[0]["message"]
        elif changed:
            reason = "Newer apps are available: " + ", ".join(changed) + "."
        elif not plan.builds and not self._moved(record, plan):
            if record["source"]["sha256"] == target.recipe.digest:
                return "reuse", "The installed environment is up to date."
            return "refresh", "Only the text of the recipe changed."
        else:
            reason = "The profile now selects other packages."
        return "upgrade" if target.upgrade else "refresh", reason

    def _moved(self, record, plan):
        """Tell whether the profile would bind the same requests to other packages now."""
        requests = record["resolved"]["packages"]["requests"]
        if not requests:
            return False
        backend = self.data["backend"]
        try:
            now = {row["hash"] for row in instances.native_nodes(
                self.profile, backend, instances.package_state(self.profile, self.data),
                [row["name" if backend == "homebrew" else "request"] for row in requests])}
        except ForgeError:
            return True
        return now != {row["hash"] for row in record["resolved"]["packages"]["nodes"]}

    # --- packages of the whole command --------------------------------------

    def packages(self, plans, *, progress=None, reselect=()):
        """Let the native backend solve all requests together; they share one profile."""
        from .apt_profiles import backend_name

        active = [plan for plan in plans if plan.action != "reuse"]
        from . import dependency_planning
        requirements = [(row["request"], plan.name if name == plan.name else f"{plan.name} → {name}")
                        for plan in active for row in plan.packages if row["solve"]
                        for name in row["required_by"]]
        self.batch = dependency_planning.solve(self.profile, requirements, scoped=True, progress=progress,
                                                reselect=reselect)
        steps = []
        for plan in active:
            steps.append([row["request"] for row in plan.packages if row["direct"]])
            steps.extend(step["with"]["specs"] for row in plan.builds for step in row["node"]["ordered"]
                         if step["uses"] == "apt.install")
        self.batch.check_order(self.profile, steps, scoped=True)
        if backend_name(self.profile) == "spack":
            from . import spack_backend as driver
        else:
            from . import homebrew_backend as driver
        result = self.batch.result
        changes = {key: [dict(row) for row in result["changes"].get(key, [])] for key in ("install", "rebuild", "remove")}
        owners = {}
        for plan in active:
            for row in plan.packages:
                for name in row["required_by"]:
                    label = plan.name if name == plan.name else f"{plan.name} → {name}"
                    owners.setdefault(driver.name_of(row["request"]), []).append(label)
        rows = [*result.get("packages", []), *result.get("resolved_packages", []), *changes["install"], *changes["rebuild"]]
        exact = self.batch.owners()
        reached = {} if exact else _reached(rows, owners)
        touched = set()
        for row in (*changes["install"], *changes["rebuild"]):
            row["required_by"] = exact.get(row.get("hash"), reached.get(row["name"], []))
            touched.add(row["name"])
        for plan in active:
            for row in plan.packages:
                if driver.name_of(row["request"]) in touched:
                    row["action"] = "install"
        self._conflicts(active, result, driver)
        return changes

    def _conflicts(self, plans, result, driver):
        """Reused apps and the packages of this solution must not bring two builds of one library."""
        for plan in plans:
            used = [(row["name"], plan.choices[row["name"]].document["native"]["packages"]) for row in plan.rows
                    if row["name"] in plan.choices and plan.choices[row["name"]].document]
            for name, choice in plan.choices.items():
                if choice.bundle:
                    used.append((name, choice.bundle.get("nodes", [])))
            names = {driver.name_of(row["request"]) for row in plan.packages if row["solve"]}
            roots = [row["hash"] for row in result.get("packages", []) if row.get("hash") and row["name"] in names]
            try:
                nodes = app_dependencies.closure(result.get("packages", []), roots)[0] if roots else []
            except ForgeError:
                nodes = []  # An installation plan can leave out build tools; the final graph is checked again.
            try:
                app_dependencies.conflicts([*used, ("the package requests", nodes)])
            except ForgeError as exc:
                self.problems.append(build_checks.failure((plan.name,), exc))

    def report(self):
        build_checks.report(self.problems)


def catalog_choices(recipe, catalog):
    """Solve a release against its build sources alone, without consulting an installed profile."""
    planner = Planner(None, None, catalog=catalog)
    choices, _ = planner.solve(Target(recipe, {}))
    planner.report()
    return choices


def _specs(node):
    return [spec for step in node["ordered"] if step["uses"] == "apt.install" for spec in step["with"]["specs"]]


def _reached(rows, owners):
    """Follow package edges from each request, so a dependency names who brought it."""
    edges = {}
    for row in rows:
        edges.setdefault(row["name"], set()).update(
            edge["name"] for edge in row.get("node", {}).get("dependencies", []))
    found = {}
    for root, labels in owners.items():
        pending, seen = [root], set()
        while pending:
            name = pending.pop(0)
            if name in seen:
                continue
            seen.add(name)
            found[name] = list(dict.fromkeys([*found.get(name, []), *labels]))
            pending += sorted(edges.get(name, ()))
    return found


def signature(choices):
    return tuple(sorted((key, item.version, item.artifact_id, str(item.source))
                        for key, item in choices.items()))


class _Search:
    """Depth-first search over the candidates of each app; one version per app and environment."""

    def __init__(self, planner, exclude, bound, upgrade, pinned):
        self.planner, self.exclude, self.bound, self.upgrade, self.pinned = planner, exclude, bound, upgrade, pinned
        self.notes, self.limited, self.origin = {}, False, {}
        self.excluded = set()

    def note(self, need, message, *, conflict=False):
        self.notes.setdefault((need.path, message), conflict)

    def run(self, chosen, pending, budget):
        if not pending:
            if self.excluded and signature(chosen) in self.excluded:
                return None
            return chosen
        need, rest = pending[0], pending[1:]
        if need.name in self.exclude:
            self.note(need, f"{need.name} is excluded, but it is needed: {' → '.join(need.path)}.")
            return None
        if len(need.path) > 2 and need.name in {label.split(" ")[0] for label in need.path[1:-1]}:
            self.note(need, "The recipes need each other: " + " → ".join(need.path[1:]) + ".")
            return None
        if known := chosen.get(need.name):
            if reason := self.planner.refuse(known, need):
                self.note(need, f"{reason} {known.label()} is needed through {' → '.join(self.origin[need.name])}.", conflict=True)
                return None
            return self.run(chosen, rest, budget)
        refused, accepted = [], False
        for choice in self.planner.options(need, self.bound, self.upgrade):
            if expected := self.planner.expected.get(need.name):
                if expected.artifact_id and choice.artifact_id != expected.artifact_id:
                    refused.append(f"The selected build of {need.name} is no longer available.")
                    continue
            version = self.pinned.get(need.name, choice.version)
            if reason := self.planner.refuse(choice, need):
                refused.append(reason)
                continue
            if choice.version != version:
                refused.append(f"This environment was installed with {need.name} {version}, which is gone. "
                               f"{choice.label()} is available. Change the recipe or upgrade the environment to accept it.")
                continue
            accepted = True
            self.origin[need.name] = need.path
            if choice.cost > budget:
                self.limited = True
                continue
            found = self.run({**chosen, need.name: choice}, [*rest, *self.planner.needs(choice, need.path)], budget - choice.cost)
            if found is not None:
                return found
        if not accepted:
            missing = self.planner._recipes(need.name)[1]
            self.note(need, " ".join(dict.fromkeys(refused)) or str(missing or f"No recipe or installed app named {need.name}."))
        return None

    def explain(self):
        """Report what no candidate could answer; otherwise the requests that contradict each other."""
        wanted = [key for key, conflict in self.notes.items() if not conflict] or list(self.notes)
        hint = "Change the request in env.yaml, or run jforge build list --available to see the recipes."
        return [build_checks.Problem(path, message, hint) for path, message in wanted]

    def edges(self, chosen, recipe):
        """Map each app to the names that need it directly."""
        found = {app["name"]: [recipe.name] for app in recipe.apps}
        for name, choice in chosen.items():
            for need in self.planner.needs(choice, (recipe.name, name)):
                found.setdefault(need.name, []).append(name)
        return {name: list(dict.fromkeys(names)) for name, names in found.items()}


def bundle_record(base, profile, workspace, node):
    """The verified result of a recipe that only installs and checks packages, or None.

    Such a recipe has no output to bind. Its last passed run counts as long as its
    inputs and every package that it selected are unchanged.
    """
    if not workspace:
        return None
    result, request = build_apps._last_run(base, Path(workspace))
    if not result or result["status"] != "passed":
        return None
    directory = base.root / "runs" / result["run_id"]
    try:
        if request.get("inputs") != builds.request_inputs(base, node, profiles.record(profile)["python"]):
            return None
        root = read_json(directory / "graph.json")["root"]
        steps = read_json(directory / "graph.lock.json")["nodes"][root]["steps"]
        native = app_dependencies.native(steps, set(steps))
        for package in native["packages"]:
            app_dependencies.check_package(package)
    except (ForgeError, OSError, KeyError):
        return None
    return {
        "name": app_name(node["config"]["id"]), "recipe_sha256": node["sha256"], "parameters": node["parameters"],
        "run_id": result["run_id"], "requests": [row for step in native["steps"] for row in step["requests"]],
        "nodes": native["packages"], "modifications": [row for step in native["steps"] for row in step["modifications"]],
        "checks": app_dependencies.checks(node["ordered"], set(steps)),
    }


# --- display without solving ---------------------------------------------------


def declared(base, profile, requested):
    """List what a recipe asks for and what is known about it. Nothing is downloaded or solved."""
    apps, seen = [], set()

    def visit(name, version, root):
        if name in seen:
            return
        seen.add(name)
        path = next(iter(sorted((profile.root / "src").glob(name + "-*/build.yaml"))), None) if profile else None
        row = {"name": name, "version": version, "requested": root, "state": "unresolved", "requires": []}
        apps.append(row)
        try:
            path = path or build_catalog.resolve(base, name, missing_ok=True, local_workspaces=False)
            loaded = builds.load(path, home=base) if path else None
        except ForgeError as exc:
            row["reason"] = str(exc)
            return
        if loaded is None:
            row["reason"] = "Its recipe is not in the local catalog. Run jforge build update."
            return
        config = loaded["config"]
        row.update(state="declared", version=version or (builds._declared_version(config) if config.get("outputs") else None),
                   packages=_specs(loaded))
        for alias, requirement in config.get("requires", {}).items():
            child = build_apps.required(base, loaded, alias, named=True)[1]
            row["requires"].append({"name": child, "version": requirement.get("version") or None})
            visit(child, None, False)

    for app in requested["apps"]:
        visit(app["name"], app["version"], True)
    return {"packages": [{"name": spec, "version": None, "prefix": None, "state": "unresolved"} for spec in requested["packages"]],
            "apps": apps, "bundles": []}
