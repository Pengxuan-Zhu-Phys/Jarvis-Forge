"""Check active archive exclusion across processes and complete records after close."""
import json
import multiprocessing as mp
from pathlib import Path
import sys
import tempfile
import traceback

BATCH = 4
N = 4000


def record(j):
    return {"uuid": "row-%05d" % j, "x": j / N, "status": "Completed",
            "details": "x" * (500 + j % 500)}


def writer(path, channel):
    from jarvishep2.io.database import StreamingHDF5Writer

    with channel:
        stream = StreamingHDF5Writer(str(path))
        try:
            for start in range(0, N, BATCH):
                batch = [record(j) for j in range(start, min(start + BATCH, N))]
                if stream.add_records(batch) != len(batch):
                    raise ValueError("Incomplete archive batch")
                # Hold the active archive until the reader has checked this batch.
                channel.send(start)
                if not channel.poll(30) or channel.recv() != start:
                    raise TimeoutError("Reader did not acknowledge the batch")
        finally:
            stream.close()


def require_busy(read, busy_error):
    try:
        read()
    except busy_error:
        return
    raise ValueError("The active archive allowed an offline read")


def trial():
    import h5py
    from jarvishep2 import __version__
    from jarvishep2.io.database import ArchiveBusyError, SimpleHDF5Writer, read_persisted_uuids

    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "DATABASE"
        path = root / "samples.hdf5"
        ctx = mp.get_context("spawn")
        parent, child = ctx.Pipe()
        proc = ctx.Process(target=writer, args=(path, child))
        proc.start()
        child.close()
        blocked = 0
        try:
            with parent:
                for start in range(0, N, BATCH):
                    if not parent.poll(30) or parent.recv() != start:
                        raise TimeoutError(f"Missing batch at row {start}")
                    require_busy(lambda: read_persisted_uuids(str(root)), ArchiveBusyError)
                    blocked += 1
                    parent.send(start)
            proc.join(30)
            if proc.exitcode != 0:
                raise RuntimeError(f"Writer did not exit cleanly: {proc.exitcode}")
            final = read_persisted_uuids(str(root))
            rows = SimpleHDF5Writer(str(path)).read_records()
            expected = [record(j) for j in range(N)]
            return {"HEP": __version__, "Python": sys.version.split()[0], "h5py": h5py.__version__,
                    "HDF5": h5py.version.hdf5_version, "active_reads_blocked": blocked,
                    "after_close": len(final), "final_match": final == {r["uuid"] for r in expected},
                    "records_match": rows == expected}
        finally:
            if proc.is_alive():
                proc.terminate()
                proc.join(10)


if __name__ == "__main__":
    try:
        evidence = trial()
    except Exception:
        print(json.dumps({"error": traceback.format_exc()}, indent=2))
        raise
    print(json.dumps(evidence, indent=2))
    if not evidence["active_reads_blocked"] or not evidence["final_match"] or not evidence["records_match"]:
        raise SystemExit(1)
