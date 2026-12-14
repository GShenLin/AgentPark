"""Local, read-only Windows IPC evidence; never reads Workbench credentials/logs."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path


def attempt(operation):
    """Keep partial evidence, making every failed observation explicit."""
    try:
        return operation()
    except Exception as exc:
        # Exception text may contain sensitive arguments; retain only type/code.
        return {'error_type': type(exc).__name__,
                'winerror': getattr(exc, 'winerror', None),
                'errno': getattr(exc, 'errno', None)}


def collect() -> dict:
    report = {'schema_version': 1, 'captured_at': datetime.now(timezone.utc).isoformat(),
              'platform': os.name, 'pid': os.getpid(), 'parent_pid': os.getppid(),
              'scope': 'Post-failure snapshot of the helper, not the exited CLI token.'}
    if os.name != 'nt':
        report['unsupported'] = 'Windows named pipes only'
        return report
    import win32api
    import win32con
    import win32file
    import win32pipe
    import win32security as security

    def token_info(token):
        get = lambda kind: security.GetTokenInformation(token, kind)
        sid = security.ConvertSidToStringSid
        return {
            'user_sid': sid(get(security.TokenUser)[0]),
            'integrity_sid': sid(get(security.TokenIntegrityLevel)[0]),
            'elevated': bool(get(security.TokenElevation)),
            'session_id': get(security.TokenSessionId),
            'has_restricting_sids': bool(security.IsTokenRestricted(token)),
            'restricted_sids': [sid(s) for s, _ in get(security.TokenRestrictedSids)],
            'groups': [{'sid': sid(s), 'attributes': flags}
                       for s, flags in get(security.TokenGroups)],
        }

    def process_info(pid):
        process = win32api.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        try:
            token = security.OpenProcessToken(process, win32con.TOKEN_QUERY)
            try:
                return {'pid': pid, **token_info(token)}
            finally:
                token.Close()
        finally:
            process.Close()

    def thread_info():
        try:
            token = security.OpenThreadToken(win32api.GetCurrentThread(),
                                            win32con.TOKEN_QUERY, True)
        except Exception as exc:
            if getattr(exc, 'winerror', None) == 1008:  # ERROR_NO_TOKEN
                return {'impersonating': False}
            raise
        try:
            return {'impersonating': True, **token_info(token)}
        finally:
            token.Close()

    report['caller'] = attempt(lambda: process_info(os.getpid()))
    report['thread'] = attempt(thread_info)
    report['parent'] = attempt(lambda: process_info(os.getppid()))

    def daemon_hint():
        pid = int((Path.home() / '.workbench/run/daemon.ready').read_text().strip())
        if pid <= 0:
            raise ValueError('Invalid daemon PID')
        return {'source': 'daemon.ready (may be stale)', 'pid': pid,
                'process': attempt(lambda: process_info(pid))}

    report['daemon_hint'] = attempt(daemon_hint)
    user_sid = report['caller'].get('user_sid')
    if not user_sid:
        report['pipe'] = {'skipped': 'Caller SID unavailable'}
        return report
    pipe = r'\\.\pipe\workbench-rpc-' + user_sid

    def probe(access, read_acl=False):
        # Anonymous SQOS prevents the server impersonating this diagnostic client.
        # Open/close only: no RPC messages, reads, writes, waits or mutations.
        handle = win32file.CreateFile(pipe, access, 0, None, win32con.OPEN_EXISTING,
                                      win32con.SECURITY_SQOS_PRESENT, None)
        try:
            result = {'opened': True}
            result['server_pid'] = attempt(lambda: win32pipe.GetNamedPipeServerProcessId(handle))
            if isinstance(result['server_pid'], int):
                result['server_process'] = attempt(lambda: process_info(result['server_pid']))
            if read_acl:
                flags = (security.OWNER_SECURITY_INFORMATION | security.GROUP_SECURITY_INFORMATION
                         | security.DACL_SECURITY_INFORMATION)
                def descriptor():
                    sd = security.GetSecurityInfo(handle, security.SE_KERNEL_OBJECT, flags)
                    return security.ConvertSecurityDescriptorToStringSecurityDescriptor(sd, 1, flags)
                result['owner_group_dacl_sddl'] = attempt(descriptor)
            return result
        finally:
            handle.Close()

    report['pipe'] = {'name': pipe,
                      'read_control': attempt(lambda: probe(win32con.READ_CONTROL, True)),
                      'duplex': attempt(lambda: probe(win32con.GENERIC_READ | win32con.GENERIC_WRITE))}
    return report


def record_failure(directory: Path, log, operation: str) -> None:
    """Diagnostic failure must be visible, but must not replace deployment failure."""
    try:
        report = collect()
        report['operation'] = operation
        target = directory / 'workbench-diagnostics.json'
        target.write_text(json.dumps(report, indent=2), encoding='utf-8')
        print(f'[INFO] Local Workbench diagnostics: {target}', file=log, flush=True)
    except Exception as exc:
        print(f'[WARN] Workbench diagnostics unavailable: {type(exc).__name__}', file=log, flush=True)


if __name__ == '__main__':
    print(json.dumps(collect(), indent=2))
