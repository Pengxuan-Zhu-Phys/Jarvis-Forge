"""Embedded Playlist, Record and Module fixtures for the static compiler.

The YAML is the design example, not a CBS-specific compiler path. Tests write
it into a temporary project and never read Jarvis-Books or the network.
"""

from __future__ import annotations

from pathlib import Path


ARITHMETIC_RECORD = """\
schema_version: 1
kind: record
name: arithmetic
revision: "1.0.0"
title: Integer addition
default: daily
subject: {id: runtime, kind: command, name: python3}
environment:
  python: {version: ">=3.11"}
parameters: {left: 1, right: 2, expected: 3}
modules:
  sum:
    type: python.call
    uses: {python: subject}
    inputs:
      function: operator.add
      args: ["${parameters.left}", "${parameters.right}"]
  verify:
    type: assert.equal
    inputs:
      actual: "${sum.result}"
      expected: "${parameters.expected}"
cases:
  addition:
    title: Adding 1 and 2 returns 3
    target: verify
    observe:
      value: {from: "${sum.result}", unit: "1", compare: record}
plans:
  check: [addition]
  daily: [addition]
execution: {require: passed}
"""


PLAYLIST = """\
schema_version: 1
kind: playlist
name: workshop
revision: "1"
title: Workshop playlist
records:
  - {card: bin/arithmetic.yaml, plan: daily}
"""


COLLIDER_DESCRIPTOR = """\
schema_version: 1
provider: collider
revision: "1.0.0"
description: Collider benchmark capabilities used as fixture data.
schemas:
  fixed-sample:
    revision: "1"
    type: object
    properties:
      events: {type: artifact, kind: file, media_type: application/gzip}
      expected: {type: integer, minimum: 1}
      marker: {type: string}
    required_properties: [events, expected]
  generated-sample:
    revision: "1"
    type: object
    properties:
      channel: {type: string, enum: [W, Z]}
      events: {type: artifact, kind: file, media_type: application/gzip}
      banner: {type: artifact, kind: file, media_type: text/plain}
      cards: {type: artifact, kind: tree, media_type: application/x-directory}
      count: {type: integer, minimum: 1}
      seed: {type: integer, minimum: 1}
      cross_section: {type: number, unit: pb}
    required_properties: [channel, events, banner, cards, count, seed]
  summary:
    revision: "1"
    type: object
    properties:
      mode: {type: string}
      analysis: {type: string}
      region: {type: string}
      count: {type: integer}
    required_properties: [mode, analysis, region, count]
  metrics:
    revision: "1"
    type: object
    properties:
      yield: {type: number, unit: events}
      yield_error: {type: number, unit: events}
      metrics:
        type: object
        properties:
          efficiency:
            type: object
            properties:
              value: {type: number, unit: "1"}
              error: {type: number, unit: "1"}
            required_properties: [value, error]
        required_properties: [efficiency]
    required_properties: [yield, yield_error, metrics]
capabilities:
  fixture:
    description: Load one fixed event sample.
    inputs:
      events: {type: artifact, kind: file, media_type: application/gzip}
      expected: {type: integer, minimum: 1}
    outputs:
      sample: {type: object, schema: collider.fixed-sample/1}
  prepare:
    description: Render one generation request.
    inputs:
      channel: {type: string, enum: [W, Z]}
      process: {type: artifact, kind: file, media_type: text/plain}
      template: {type: artifact, kind: file, media_type: text/plain}
      model: {type: artifact, kind: tree, media_type: application/x-directory}
      pdf: {type: artifact, kind: tree, media_type: application/x-directory}
      events: {type: integer, minimum: 1}
      seed: {type: integer, minimum: 1}
    outputs:
      cards: {type: artifact, kind: tree, media_type: application/x-directory}
  generate:
    description: Run one generator and keep its banner.
    inputs:
      cards: {type: artifact, kind: tree, media_type: application/x-directory}
      model: {type: artifact, kind: tree, media_type: application/x-directory}
      pdf: {type: artifact, kind: tree, media_type: application/x-directory}
    outputs:
      events: {type: artifact, kind: file, media_type: application/gzip}
      banner: {type: artifact, kind: file, media_type: text/plain}
    tools:
      generator: {capability: mg5-pythia8, required: true}
  verify:
    description: Bind generated files to the requested channel.
    inputs:
      channel: {type: string, enum: [W, Z]}
      expected: {type: integer, minimum: 1}
      seed: {type: integer, minimum: 1}
      events: {type: artifact, kind: file, media_type: application/gzip}
      banner: {type: artifact, kind: file, media_type: text/plain}
      cards: {type: artifact, kind: tree, media_type: application/x-directory}
    outputs:
      sample: {type: object, schema: collider.generated-sample/1}
  analyze:
    description: Run one analysis on a fixture or on named samples.
    one_of:
      - [fixture]
      - [samples]
    inputs:
      settings: {type: artifact, kind: file, media_type: application/yaml}
      analysis: {type: string}
      region: {type: string}
      seed: {type: integer, minimum: 1}
      fixture:
        type: object
        required: false
        schema: collider.fixed-sample/1
      samples:
        type: object
        required: false
        properties:
          W: {type: object, schema: collider.generated-sample/1}
          Z: {type: object, schema: collider.generated-sample/1}
        required_properties: [W, Z]
    outputs:
      config: {type: artifact, kind: file, media_type: application/yaml}
      result: {type: artifact, kind: file, media_type: application/json}
      count: {type: integer}
      summary: {type: object, schema: collider.summary/1}
    tools:
      program: {capability: collider.analyze, required: true}
  normalize:
    description: Turn one summary into yield and efficiency.
    inputs:
      summary: {type: object, schema: collider.summary/1}
    outputs:
      metrics: {type: object, schema: collider.metrics/1}
"""


GENERATE_EVENTS = """\
schema_version: 1
kind: module
name: generate-events
revision: "1.0.0"
imports:
  collider: {provider: collider, revision: "1.0.0", descriptor: modules/collider.yaml}
tools:
  generator: {capability: mg5-pythia8}
inputs:
  channel: {type: string, enum: [W, Z]}
  process: {type: artifact, kind: file, media_type: text/plain}
  template: {type: artifact, kind: file, media_type: text/plain}
  model: {type: artifact, kind: tree, media_type: application/x-directory}
  pdf: {type: artifact, kind: tree, media_type: application/x-directory}
  events: {type: integer, minimum: 1}
  seed: {type: integer, minimum: 1}
modules:
  prepare:
    type: collider.prepare
    inputs:
      channel: "${inputs.channel}"
      process: "${inputs.process}"
      template: "${inputs.template}"
      model: "${inputs.model}"
      pdf: "${inputs.pdf}"
      events: "${inputs.events}"
      seed: "${inputs.seed}"
  simulate:
    type: collider.generate
    uses: {generator: generator}
    inputs:
      cards: "${prepare.cards}"
      model: "${inputs.model}"
      pdf: "${inputs.pdf}"
    resources: {cores: 1, memory: 8G, time: 4h}
  verify:
    type: collider.verify
    inputs:
      channel: "${inputs.channel}"
      expected: "${inputs.events}"
      seed: "${inputs.seed}"
      events: "${simulate.events}"
      banner: "${simulate.banner}"
      cards: "${prepare.cards}"
outputs:
  sample:
    type: object
    schema: collider.generated-sample/1
    from: "${verify.sample}"
"""


ATLAS_RECORD = """\
schema_version: 1
kind: record
name: cbs-test-atlas
revision: "1.0.0"
title: ATLAS single B to bH at 1200 GeV, kappa 0.4
default: physics
subject: {id: cbs, kind: app, name: cbs, entry: CBS}
environment:
  profiles: [ubuntu24, ubuntu26]
  exclude: [rivet]
tools:
  generator:
    kind: app
    name: mg5-pythia8
    package: jforge-mg5amc
    entry: bin/mg5_aMC
imports:
  collider: {provider: collider, revision: "1.0.0", descriptor: modules/collider.yaml}
  generate-events: {path: modules/generate-events.yaml, revision: "1.0.0"}
parameters:
  analysis: ATLAS_EXOT_2019_04
  region: SR
  events: 20000
  seed_w: 4242
  seed_z: 4243
  seed_cbs: 1337
inputs:
  fixed:
    path: data/smoke-cases/atlas-bh/smoke.hepmc.gz
    media_type: application/gzip
    sha256: 7c33d38998e1097736870d0706ac9ff4190c032fc1fc44d8abf89f467c6d4b15
  settings: {path: data/smoke-cases/atlas-bh/cbs.yaml, media_type: application/yaml}
  proc_w: {path: data/physics-cases/atlas-bh/generate-w/proc_card.dat, media_type: text/plain}
  proc_z: {path: data/physics-cases/atlas-bh/generate-z/proc_card.dat, media_type: text/plain}
  template: {path: deps/templates/launch.mg5, media_type: text/plain}
  model:
    url: https://cp3.irmp.ucl.ac.be/projects/feynrules/raw-attachment/wiki/NLOModels/vlq_v4_4fns.ufo.tgz
    sha256: 48f1375ffef101a22acc11c57701dd7ae5e610973d112b0471e0f7ce8b58cd8c
    unpack: true
    media_type: application/x-directory
  pdf:
    url: https://lhapdfsets.web.cern.ch/current/NNPDF23_lo_as_0130_qed.tar.gz
    sha256: 60d3c1df1c31e5840f91f4217163ae30a256b9291a5adc894882e86607ef5d63
    unpack: true
    media_type: application/x-directory
modules:
  fixture:
    type: collider.fixture
    inputs: {events: "${inputs.fixed}", expected: 1}
  quick:
    type: collider.analyze
    uses: {program: subject}
    inputs:
      settings: "${inputs.settings}"
      analysis: "${parameters.analysis}"
      region: "${parameters.region}"
      seed: "${parameters.seed_cbs}"
      fixture: "${fixture.sample}"
  check-count:
    type: assert.equal
    inputs: {actual: "${quick.count}", expected: 1}
  w:
    type: generate-events
    uses: {generator: generator}
    inputs:
      channel: W
      process: "${inputs.proc_w}"
      template: "${inputs.template}"
      model: "${inputs.model}"
      pdf: "${inputs.pdf}"
      events: "${parameters.events}"
      seed: "${parameters.seed_w}"
    reuse: true
  z:
    type: generate-events
    uses: {generator: generator}
    inputs:
      channel: Z
      process: "${inputs.proc_z}"
      template: "${inputs.template}"
      model: "${inputs.model}"
      pdf: "${inputs.pdf}"
      events: "${parameters.events}"
      seed: "${parameters.seed_z}"
    reuse: true
  analyze:
    type: collider.analyze
    uses: {program: subject}
    inputs:
      settings: "${inputs.settings}"
      analysis: "${parameters.analysis}"
      region: "${parameters.region}"
      seed: "${parameters.seed_cbs}"
      samples: {W: "${w.sample}", Z: "${z.sample}"}
    resources: {cores: 1, memory: 8G, time: 2h}
  normalize:
    type: collider.normalize
    inputs: {summary: "${analyze.summary}"}
cases:
  smoke:
    title: Read one fixed HepMC event and verify the CBS report
    target: check-count
    evidence: ["${quick.config}", "${quick.result}"]
  signal:
    title: Measure ATLAS SR yield and efficiency from W and Z
    target: normalize
    evidence:
      - "${w.sample}"
      - "${z.sample}"
      - "${analyze.config}"
      - "${analyze.result}"
      - "${normalize.metrics}"
    observe:
      yield:
        from: "${normalize.metrics}"
        pointer: /yield
        uncertainty_pointer: /yield_error
        unit: events
        compare: record
      efficiency:
        from: "${normalize.metrics}"
        pointer: /metrics/efficiency/value
        uncertainty_pointer: /metrics/efficiency/error
        unit: "1"
        compare: record
plans:
  check: [smoke]
  physics: [signal]
execution: {require: complete}
"""


LOCAL_FILES = (
    "data/smoke-cases/atlas-bh/smoke.hepmc.gz",
    "data/smoke-cases/atlas-bh/cbs.yaml",
    "data/physics-cases/atlas-bh/generate-w/proc_card.dat",
    "data/physics-cases/atlas-bh/generate-z/proc_card.dat",
    "deps/templates/launch.mg5",
)


def write_text(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def write_arithmetic(root: Path, *, playlist: bool = False) -> Path:
    write_text(root, "bin/arithmetic.yaml", ARITHMETIC_RECORD)
    if playlist:
        write_text(root, "jarvis.forge.yaml", PLAYLIST)
    return root


def write_atlas(root: Path, *, smoke: bool = True) -> Path:
    write_text(root, "modules/collider.yaml", COLLIDER_DESCRIPTOR)
    write_text(root, "modules/generate-events.yaml", GENERATE_EVENTS)
    write_text(root, "bin/atlas.yaml", ATLAS_RECORD)
    for relative in LOCAL_FILES:
        if relative.endswith("smoke.hepmc.gz") and not smoke:
            continue
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
    return root
