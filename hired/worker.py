"""Separate durable resume-analysis worker: python -m hired.worker."""
import argparse
from pathlib import Path
import tempfile
import threading
import time
import multiprocessing

from hired import queue, storage
from hired.sessions import SessionStore


def analyze(raw,filename):
    from hired import app
    path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=Path(filename).suffix,delete=False) as file:
            file.write(raw)
            path = Path(file.name)
        text = app.parse_resume(path)
    finally:
        if path is not None:
            path.unlink(missing_ok=True)
    info = app.extract_structured_info(text)
    ranker = app.get_ranker(wait=False)
    roles = app.suggest_roles(info,ranker=ranker)
    jobs = app.find_live_jobs(roles,wait=False)
    return (app.build_report(info,roles),app._sanitize_roles(roles),app.assess_resume(info),app._compact_live_jobs(jobs))


def process_job(job):
    store = SessionStore.configured()
    stop = threading.Event()
    def heartbeat():
        while not stop.wait(30):
            try:
                if not queue.renew(job):
                    return
            except Exception:
                return  # Expiry prevents an unrenewed worker from committing.
    pulse = threading.Thread(target=heartbeat,daemon=True)
    pulse.start()
    try:
        key,raw,filename = queue.decode(job,store.cipher)
        result = analyze(raw,filename)
        queue.complete(job,key,raw,filename,result)
    except Exception as exc:
        from hired.ingestion.exceptions import ResumeParsingError
        queue.fail(job,permanent=isinstance(exc,(ResumeParsingError,ValueError)))
        print("Analysis attempt failed; job status recorded.",flush=True)
    finally:
        stop.set()
        pulse.join(timeout=2)


def run_once(store):
    job = queue.claim()
    if job is None:
        return False
    # A malformed or expensive document cannot hold a worker indefinitely.
    child = multiprocessing.get_context("spawn").Process(target=process_job,args=(job,))
    child.start()
    try:
        child.join(timeout=120)
        if child.is_alive():
            child.terminate()
            child.join(timeout=10)
            queue.fail(job)
        elif child.exitcode != 0:
            queue.fail(job)
    finally:
        if child.is_alive():
            child.terminate()
            child.join(timeout=10)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once",action="store_true")
    args = parser.parse_args()
    storage.initialize()
    queue.initialize()
    store = SessionStore.configured()
    try:
        while True:
            try:
                worked = run_once(store)
            except Exception:
                # No raw exception or resume content in the worker log.
                print("Worker storage unavailable; retrying shortly.",flush=True)
                if args.once:
                    raise
                time.sleep(3)
                continue
            if args.once:
                break
            if not worked:
                time.sleep(1)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
