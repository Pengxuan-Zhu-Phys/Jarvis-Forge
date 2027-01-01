"""Verify the Forge receipt behind a saved Calculator output. No format parsing."""

from pathlib import Path

from .adapters.protocol import verify_response
from .checkpoint import checked_file, load_outcome
from .identity import canonical, digest_matches, strict_loads
from .layout import attempt_path


class Producers:
    def __init__(self, call):
        self.root = Path(call["run_dir"])
        self.context = call["context"]
        plan = strict_loads(checked_file(self.root, "plan.json").read_text(encoding="utf-8"))
        if not digest_matches(plan) or plan["digest"] != self.context["plan_digest"]:
            raise ValueError("Changed execution plan")
        self.bindings = plan["bindings"]
        self.modules = {row["instance"]: row for row in plan["modules"]}

    def verify(self, value, file):
        """Match a whole exported port, including its handle, against this run's sealed attempt."""
        if (
            not isinstance(file, dict)
            or file["kind"] != "file"
            or file["uri"] != "artifact://" + file["path"]
        ):
            raise ValueError("Expected a saved output file")
        path = checked_file(self.root, file["path"])
        relative = path.relative_to(self.root)
        if (
            len(relative.parts) < 7
            or relative.parts[0] != "modules"
            or relative.parts[3:5] != ("saved", "output")
        ):
            raise ValueError("Expected a Calculator output snapshot")
        folder = self.root.joinpath(*relative.parts[:3])
        request = strict_loads(checked_file(folder, "request.json").read_text(encoding="utf-8"))
        node = self.modules[request["instance"]]
        if (
            request["context"] != self.context
            or node["provider"] != "calculator"
            or node["capability"] != "step"
            or folder != self.root / attempt_path(node["directory"], request["attempt"])
        ):
            raise ValueError("Unexpected Calculator producer")
        receipt = strict_loads(checked_file(folder, "outcome.json").read_text(encoding="utf-8"))
        response = load_outcome(folder, request)["response"]
        if verify_response(response, request) or response["status"] != "succeeded":
            raise ValueError("Invalid producer receipt")
        if not any(canonical(item) == canonical(value) for item in response["outputs"].values()):
            raise ValueError("Readout differs from the producer's exported value")
        args = request["inputs"]
        step = args["step"]
        sources = {slot["name"]: args[slot["source"]]["sha256"] for slot in step["input"] if "source" in slot}
        tools = {
            use["slot"]: {
                k: v for k, v in self.bindings[use["tool"]].items() if k in ("name", "version", "digest")
            }
            for use in node["uses"]
        }
        bindings = {}
        if "bindings.json" in receipt["files"]:
            bindings = strict_loads(checked_file(folder, "bindings.json").read_text(encoding="utf-8"))
        return {
            "bindings": bindings,
            "instance": node["instance"],
            "attempt": request["attempt"],
            "recipe": args["layout"]["recipe"],
            "tools": tools,
            "sources": sources,
            "data": step["data"],
            "slots": {slot["name"]: slot for slot in step["output"]},
            "slot": relative.parts[5],
        }
