# Jarvis-HEP full acceptance report

From Jarvis-Forge, run this after the source-backed HEP playlist has finished.

```sh
python tools/validation/acceptance_report /path/to/playlist
```

Use the same Forge home, interpreter and product environment as the acceptance run. The exporter needs the working Forge checkout on the Python import path, JarvisPLOT 2.2.3 with its report dependencies and fonts, PyMuPDF and PyYAML. The `jplot` command must resolve to that environment. A new UTC-stamped directory is placed beside the playlist. Use `--out PATH` to choose another new directory. It never updates an older report or runs tests.

## What gets regenerated

* Forge selects the latest full acceptance run for each record. The runs may have different IDs and times. The exporter verifies the sealed records, checks the declared cases and rejects incomplete selections, stale inputs and duplicate pytest node IDs. A diagnostic rerun cannot replace a complete record.
* The archive supplies verdicts, individual pytest timings, measured values and comparisons. A permitted skip remains a skip. Case pages distinguish source checks from measured values. Short source excerpts are for locating checks. Full definitions, unrounded values and run IDs are retained in the output data.
* `groups.txt` maps records to functional sections. The two selectors on the sampling record separate its pytest cases from independent examples. A change in case count or duration requires no edits. New record families need a section mapping. The case number is a location within this edition. Compare editions by record and node ID or case key.
* `plots.py` renders the current unit-square scan archives with JarvisPLOT. `prepare_frame.py` binds current totals to the stock A4 frame. The report uses native headings, tables, two-column groups and figures. The widths of table fields follow the data. `render.py` uses the JarvisPLOT 2.2.3 page preparation API in batches of 80, retaining global page numbers. `assemble.py` adds navigation without changing the printed content.
* Each edition is created in a clean staging directory. Historical demonstration traces and earlier PDFs are excluded. No cached single-test result supplies data to a later run.

## Outputs

Open `Jarvis-HEP-Acceptance.pdf` for the linked report or `Jarvis-HEP-Acceptance-Design.pdf` for the design grid. The front page links to the function indexes. Click an index row to reach the case, the case list label to return, or the final line of an index to go to the overview. The outline groups cases under their functions.

`case-index.csv` lists the complete case IDs and pages. `suite.json`, `receipts/` and `measurements/` contain the extracted evidence. Retain the original Forge archives to reverify the seals. To rebuild the same edition from its frozen report card in the output directory, run `python render.py` followed by `python assemble.py`. For new results always run the command above against the playlist.


## One editable file per pytest case

By default the library lives at `<playlist>/report-templates/pytest/`. Use `--templates PATH` to keep the same library across new playlist directories. Point it to the parent of `pytest/`. The library lives outside the plan inputs. Each generated report also includes its own frozen copy in `templates/`. Edit the library for future runs.

Look up the test in `case-index.csv`. The `template` column is relative to either library root. Files are grouped by test module and class. The readable filename ends with a digest of the full node ID, including the parameter ID. Position in the report and result status never enter the key.

* Set `title`, `method` and `criterion` on one file to override that test's wording. A null value inherits the current record definition.
* Order `sections` as needed. Keep `location`, `run` and `result` so every page identifies the evidence. Optional entries are `method`, `criterion`, `checks` and `evidence`. Set `max_checks` to limit the source excerpts.
* The current collected cases drive the report. Missing files are created with defaults. Existing files are never overwritten. A removed test disappears from the next book and its edited template remains available. A changed node ID, including a parameter rename, is treated as a new case.
* A case template only controls presentation. Changes to the actual acceptance criterion belong in the test or record and require new evidence.

Run the offline template checks from Jarvis-Forge with `python -m unittest discover -s tools/validation/acceptance_report`.
