"""Failure evidence must not turn into retries or obscure deployment errors."""
import importlib.util
import io
import json
from pathlib import Path
import subprocess

import pytest


@pytest.fixture
def modules(monkeypatch):
    directory = Path(__file__).resolve().parents[1] / 'deploy/peer-network'
    monkeypatch.syspath_prepend(str(directory))
    def load(name):
        spec = importlib.util.spec_from_file_location(name, directory / f'{name}.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    return load('workbench_diagnostics'), load('deploy_frontend')


def test_record_snapshot(modules, monkeypatch, tmp_path):
    diagnostics, _ = modules
    monkeypatch.setattr(diagnostics, 'collect', lambda: {'pid': 123})
    log = io.StringIO()
    diagnostics.record_failure(tmp_path, log, 'exec')
    assert json.loads((tmp_path / 'workbench-diagnostics.json').read_text()) == {
        'pid': 123, 'operation': 'exec'}
    assert 'workbench-diagnostics.json' in log.getvalue()


def test_diagnostic_failure_visible_without_sensitive_exception_text(modules, monkeypatch, tmp_path):
    diagnostics, _ = modules
    def fail():
        raise OSError('secret-value')
    monkeypatch.setattr(diagnostics, 'collect', fail)
    log = io.StringIO()
    diagnostics.record_failure(tmp_path, log, 'exec')
    assert 'unavailable: OSError' in log.getvalue()
    assert 'secret-value' not in log.getvalue()
    assert diagnostics.attempt(fail)['error_type'] == 'OSError'
    assert 'secret-value' not in json.dumps(diagnostics.attempt(fail))


@pytest.mark.parametrize('failure', ['exit', 'timeout', 'oserror', 'success'])
def test_deployment_records_failure_without_retry(modules, monkeypatch, tmp_path, failure):
    _, deploy = modules
    monkeypatch.setattr(deploy, 'ROOT', tmp_path)
    monkeypatch.setattr(deploy.shutil, 'which', lambda _: 'workbench')
    monkeypatch.setattr(deploy, 'package', lambda *_: 'a' * 64)
    calls, snapshots = [], []
    def run(args, **kwargs):
        calls.append(args)
        if failure == 'timeout':
            raise subprocess.TimeoutExpired('workbench', 1)
        if failure == 'oserror':
            raise PermissionError('denied')
        if failure == 'exit':
            return subprocess.CompletedProcess(args, 6, '', 'Access is denied')
        output = ('a' * 64 + ' index.html') if len(calls) == 1 else (
            '{"status":"installed","unchanged":true}' if len(calls) == 4 else '')
        return subprocess.CompletedProcess(args, 0, output, '')
    monkeypatch.setattr(deploy.subprocess, 'run', run)
    monkeypatch.setattr(deploy, 'record_failure', lambda path, log, op: snapshots.append((path, op)))
    if failure == 'success':
        deploy.deploy(io.StringIO())
        assert len(calls) == 4
        assert not snapshots
    else:
        expected = {'exit': RuntimeError, 'timeout': subprocess.TimeoutExpired,
                    'oserror': PermissionError}[failure]
        with pytest.raises(expected):
            deploy.deploy(io.StringIO())
        assert len(calls) == len(snapshots) == 1
        assert snapshots[0][0].is_dir()
        assert snapshots[0][1] == 'exec'
