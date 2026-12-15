"""Who asks for packages and apps: the user directly, or one named environment.

Work for a named environment fills the shared inventory of the profile. It does
not become a direct request, does not switch a version of `default` and never
reads a workspace outside the Forge home. The service that installs an
environment states this once; every nested apt and build call then sees it.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from .storage import ForgeError

_CURRENT = ContextVar("forge_environment_request", default=None)


@dataclass
class Request:
    """One environment and the apps that its plan chose.

    `apps` maps every app of the graph to the chosen artifact. None means that the
    app is built from `sources[name]` with `parameters[name]`. An app that is not
    listed was not in the plan, so a build must never pick it by itself.
    """

    environment: str
    apps: dict = field(default_factory=dict)
    sources: dict = field(default_factory=dict)
    parameters: dict = field(default_factory=dict)

    def artifact(self, name):
        if name not in self.apps:
            raise ForgeError(f"The plan of environment {self.environment} does not contain the app {name}.", code=1,
                             hint="Run the same command again to compute a new plan.")
        return self.apps[name]

    def built(self, rows):
        for row in rows:
            if row["name"] in self.apps:
                self.apps[row["name"]] = row["artifact_id"]


def current():
    return _CURRENT.get()


@contextmanager
def requested_by(request):
    token = _CURRENT.set(request)
    try:
        yield request
    finally:
        _CURRENT.reset(token)
