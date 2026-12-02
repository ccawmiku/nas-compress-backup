import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import core, worker, archive
from conftest import make_task


class FakeCloud:
    remote = {}
    tasks = []

    def close(self):
        pass

    def task_destination(self, task):
        result = '/bd/群晖压缩备份/' + task['id']
        core.execute('UPDATE tasks SET cloud_dest=? WHERE id=?', (result, task['id']))
        return result

    def ensure_folder(self, parent, name):
        return parent.rstrip('/') + '/' + name

    def files(self, path, refresh=False):
        prefix = path.rstrip('/') + '/'
        return [SimpleNamespace(name=k[len(prefix):], size=len(v), isDirectory=False)
                for k, v in self.remote.items() if k.startswith(prefix) and '/' not in k[len(prefix):]]

    def copy_tasks(self):
        return self.tasks

    def uploads(self, destination):
        return {}

    def start_copy(self, source, destination, overwrite=False):
        relative = source.split('/nas-compress-backup/', 1)[1]
        path = core.OUT / relative
        data = path.read_bytes()
        self.remote[destination + '/' + path.name] = data
        import time
        self.tasks.append(SimpleNamespace(sourcePath=source, destPath=destination,
            status=3, failedFiles=0, failedFolders=0, uploadedBytes=len(data),
            startTime=SimpleNamespace(seconds=int(time.time()), nanos=time.time_ns() % 1_000_000_000)))

    def delete_owned_group(self, path, task_dest):
        assert path.startswith(task_dest + '/groups/')
        for key in list(self.remote):
            if key.startswith(path + '/'):
                del self.remote[key]


def tools_available():
    return shutil.which(os.getenv('NCB_7ZZ', '7zz')) and shutil.which(os.getenv('NCB_PAR2', 'par2'))


@pytest.mark.skipif(not tools_available(), reason='7zz and par2 are required for integration tests')
def test_small_files_fill_4096_member_pack_then_overflow(state):
    from app.scan import scan_task
    for index in range(4097):
        (state / ('small-%04d.txt' % index)).write_text(str(index), encoding='utf-8')
    task = make_task(state)
    scan_task(task)
    archive.prepare_candidates(task)
    assert core.one('SELECT COUNT(*) n FROM scan WHERE sha256 IS NOT NULL')['n'] == 4096
    group = archive.create_group(task)
    assert archive.build_pack(task, group)
    first = core.one('SELECT pack,COUNT(*) n,SUM(length) bytes FROM members GROUP BY pack')
    assert first['n'] == 4096 and first['bytes'] < core.PACK_PAYLOAD
    archive.prepare_candidates(task)
    assert archive.build_pack(task, group)
    assert sorted(r['n'] for r in core.rows('SELECT COUNT(*) n FROM members GROUP BY pack')) == [1,4096]


def process(task):
    worker.start_run(task)
    for _ in range(30):
        current = core.one('SELECT * FROM tasks WHERE id=?', (task['id'],))
        if current['operation'] is None:
            return current
        worker.one_group(current)
    raise AssertionError('Pipeline did not finish')


@pytest.mark.skipif(not tools_available(), reason='7zz and par2 are required for integration tests')
def test_bounded_fragment_pipeline_incremental_and_par2(state, monkeypatch, tmp_path):
    FakeCloud.remote = {}
    FakeCloud.tasks = []
    monkeypatch.setattr(worker, 'Cloud', FakeCloud)
    large = state / '大文件.mp4'
    content = os.urandom(core.PACK_PAYLOAD * 5 + 71)
    large.write_bytes(content)
    (state / '说明.txt').write_text('第一版\n', encoding='utf-8')
    task = make_task(state)
    result = process(task)
    assert result['status'] == 'complete'
    parity_logs = core.rows("SELECT message FROM logs WHERE message LIKE '冗余计划：%'")
    assert parity_logs and all(' MB，恢复块 ' in row['message'] and ' 字节' not in row['message'] for row in parity_logs)
    assert result['last_completed'] >= result['last_success']
    assert worker.next_due(result) == result['last_completed'] + 7 * 86400
    files = core.rows('SELECT * FROM files WHERE task_id=?', (task['id'],))
    assert len(files) == 2
    record = next(f for f in files if f['path'] == str(large))
    parts = json.loads(record['parts'])
    assert len(parts) == 6
    assert record['sha256'] == hashlib.sha256(content).hexdigest()
    assert core.disk_used() == 0
    assert all(len(value) <= core.MAX_UPLOAD for value in FakeCloud.remote.values())
    # Restore from a replica of the published task directory and its encrypted index.
    downloaded = tmp_path / 'downloaded'
    prefix = result['cloud_dest'] + '/'
    for remote, data in FakeCloud.remote.items():
        if remote.startswith(prefix):
            path = downloaded / remote[len(prefix):]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    generation = result['catalog_generation']
    receipt, = downloaded.glob(f'catalog-*/catalog-{generation}-*.json')
    index_archive = receipt.parent / json.loads(receipt.read_text(encoding='utf-8'))['objects'][0]['name']
    seven = os.getenv('NCB_7ZZ', '7zz')
    password = 'fixture-password-only'
    extracted = subprocess.run([seven, 'x', '-so', '-p' + password, str(index_archive), 'current-index.json'],
                               check=True, capture_output=True, timeout=30)
    index = tmp_path / 'current-index.json'
    index.write_bytes(extracted.stdout)
    password_file = tmp_path / 'archive-password.txt'
    password_file.write_text(password, encoding='utf-8')
    output = tmp_path / 'restored' / large.name
    restore = [sys.executable, str(Path(__file__).resolve().parents[1] / 'scripts' / 'restore_file.py'),
               '--index', str(index), '--archives', str(downloaded), '--path', str(large),
               '--output', str(output), '--password-file', str(password_file), '--7zz', seven]

    first_pack = downloaded / 'groups' / parts[0]['group'] / parts[0]['archive']
    wrong = subprocess.run([seven, 'l', '-pwrong-fixture-password', str(first_pack)], capture_output=True, timeout=30)
    assert wrong.returncode != 0
    assert parts[0]['entry'].encode() not in wrong.stdout

    # A missing later pack must leave no partial output, so repair can be retried.
    repair = downloaded / 'groups' / parts[1]['group']
    missing = repair / parts[1]['archive']
    assert missing != first_pack
    expected = core.digest_file(missing)
    missing.unlink()
    large.unlink()
    failed = subprocess.run(restore, capture_output=True, text=True, timeout=30)
    assert failed.returncode != 0
    assert 'Fragment verification failed' in failed.stderr
    assert not output.exists()
    assert not output.with_suffix(output.suffix + '.partial').exists()

    subprocess.run([os.getenv('NCB_PAR2', 'par2'), 'repair', '-q', '-t1', '-m96', 'recovery.par2'],
                   cwd=repair, check=True, capture_output=True, timeout=60)
    assert core.digest_file(missing) == expected
    subprocess.run(restore, check=True, capture_output=True, timeout=30)
    assert output.read_bytes() == content
    output.write_bytes(b'existing destination')
    refused = subprocess.run(restore, capture_output=True, text=True, timeout=30)
    assert refused.returncode != 0
    assert 'Output already exists' in refused.stderr
    assert output.read_bytes() == b'existing destination'

    # Next run is incremental: a deleted NAS source keeps its last cloud mapping.
    (state / '说明.txt').write_text('第二版\n', encoding='utf-8')
    core.execute("UPDATE tasks SET operation='backup',status='queued',run_id=NULL,manual=1 WHERE id=?", (task['id'],))
    result = process(core.one('SELECT * FROM tasks WHERE id=?', (task['id'],)))
    assert result['status'] == 'complete'
    assert core.one('SELECT present FROM files WHERE path=?', (str(large),))['present'] == 0
    assert core.one('SELECT sha256 FROM files WHERE path=?', (str(state / '说明.txt'),))['sha256'] == hashlib.sha256('第二版\n'.encode()).hexdigest()
    assert core.disk_used() == 0

