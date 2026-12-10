from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import os
import re
import secrets
import subprocess
import sys
import zipfile

import pytest

from hired import storage, queue
from hired.sessions import SessionStore


def resume():
    stream = BytesIO()
    with zipfile.ZipFile(stream,'w') as z:
        z.writestr('word/document.xml','<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Student Resume. Python SQL data analysis projects. Built reports with Python and improved processing speed by 20 percent.</w:t></w:r></w:p></w:body></w:document>')
    return stream.getvalue()


@pytest.fixture
def setup_queue(tmp_path,monkeypatch):
    monkeypatch.setattr(storage,'DATA_DIR',tmp_path)
    monkeypatch.setattr(storage,'DB_PATH',tmp_path/'hired.sqlite3')
    monkeypatch.setenv('HIRED_DATA_DIR',str(tmp_path))
    keyfile=tmp_path/'worker.key';keyfile.write_bytes(secrets.token_bytes(32))
    monkeypatch.setenv('HIRED_SESSION_KEY_FILE',str(keyfile))
    storage.initialize();queue.initialize()
    owner=storage.create_user('owner@example.test','long-password-for-queue',return_key=True)
    store=SessionStore.configured()
    return owner,store


def test_reclaim_and_atomic_completion(setup_queue):
    owner,store=setup_queue
    raw=resume()
    jid=queue.enqueue(owner[0],owner[2],'resume.docx',raw,store.cipher)
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims=list(pool.map(lambda _:queue.claim(),range(2)))
    assert sum(job is not None for job in claims)==1
    old=next(job for job in claims if job)
    with storage._connect() as db:
        db.execute('UPDATE analysis_jobs SET lease_until=0 WHERE id=?',(jid,))
    new=queue.claim()
    assert not queue.complete(old,owner[2],raw,'resume.docx',('report',[],[],None))
    assert queue.complete(new,owner[2],raw,'resume.docx',('report',[],[],None))
    assert not queue.complete(new,owner[2],raw,'resume.docx',('duplicate',[],[],None))
    assert len(storage.list_reports(owner[0],owner[2]))==1
    with storage._connect() as db:
        assert db.execute('SELECT payload FROM analysis_jobs WHERE id=?',(jid,)).fetchone()[0] is None


def test_recovery_in_separate_worker_process(setup_queue):
    owner,store=setup_queue
    jid=queue.enqueue(owner[0],owner[2],'resume.docx',resume(),store.cipher)
    # First process claims and exits before processing, as a crashed worker would.
    subprocess.run([sys.executable,'-c','from hired import queue; assert queue.claim()'],check=True,capture_output=True)
    with storage._connect() as db:
        db.execute('UPDATE analysis_jobs SET lease_until=0 WHERE id=?',(jid,))
    result=subprocess.run([sys.executable,'-m','hired.worker','--once'],check=True,capture_output=True,text=True,timeout=45)
    assert queue.status(owner[0],jid)['state']=='completed',result.stdout
    assert len(storage.list_reports(owner[0],owner[2]))==1


def test_upload_csrf_and_job_ownership(setup_queue):
    from starlette.testclient import TestClient
    from hired.asgi import create_app
    owner,store=setup_queue
    other=storage.create_user('other@example.test','long-password-for-queue',return_key=True)
    with TestClient(create_app(),follow_redirects=False) as client:
        def login(email):
            client.cookies.clear()
            page=client.get('/login')
            token=re.search(r'name="csrf" value="([^"]+)"',page.text)[1]
            assert client.post('/login',data={'username':email,'password':'long-password-for-queue','csrf':token}).status_code==303
            return re.search(r'name="csrf" value="([^"]+)"',client.get('/').text)[1]
        token=login(owner[1])
        files={'resume':('resume.docx',resume(),'application/vnd.openxmlformats-officedocument.wordprocessingml.document')}
        assert client.post('/analyze',files=files).status_code==400
        response=client.post('/analyze',data={'csrf':token},files=files)
        assert response.status_code==303
        location=response.headers['location']
        page=client.get(location)
        assert page.status_code==200 and page.headers['refresh']=='2'
        assert location in client.get('/history').text
        subprocess.run([sys.executable, '-m', 'hired.worker', '--once'],
                       check=True, capture_output=True, timeout=45)
        assert client.get(location).status_code == 303
        report = storage.list_reports(owner[0], owner[2])[0]
        download = f"/resume/{report['id']}"
        assert client.get(download).content == files['resume'][1]
        login(other[1])
        assert client.get(location).status_code==404
        assert client.get(download).status_code == 404
        client.cookies.clear()
        assert client.get(location).status_code==404


def test_failed_jobs_erase_payload_and_account_deletion_cascades(setup_queue):
    owner,store=setup_queue
    jid=queue.enqueue(owner[0],owner[2],'resume.docx',resume(),store.cipher)
    for _ in range(3):
        job=queue.claim();queue.fail(job)
    assert queue.status(owner[0],jid)['state']=='failed'
    with storage._connect() as db:
        assert db.execute('SELECT payload FROM analysis_jobs WHERE id=?',(jid,)).fetchone()[0] is None
    assert storage.delete_user(owner[0],'long-password-for-queue')
    assert queue.status(owner[0],jid) is None
