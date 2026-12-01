"""Switch managed data directories while retaining live process log sources."""
import base64
import copy
import contextlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path


# Compare SIDs instead of localized account names. Ownership and DELETE_CHILD on an ancestor
# also matter because those rights can replace an otherwise private directory.
_ACL_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$sidType = [System.Security.Principal.SecurityIdentifier]
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$owners = @($user, 'S-1-5-18', 'S-1-5-32-544')
$ancestorOwners = $owners + 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
$rights = [System.Security.AccessControl.FileSystemRights]
$replaceRights = $rights::DeleteSubdirectoriesAndFiles -bor $rights::Delete -bor $rights::ChangePermissions -bor $rights::TakeOwnership
$writeRights = $replaceRights -bor $rights::Write

function Check-Item($item, $allowedOwners, $mask) {
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'reparse point' }
    $acl = if ($item.PSIsContainer) { [IO.Directory]::GetAccessControl($item.FullName) }
           else { [IO.File]::GetAccessControl($item.FullName) }
    if ($acl.GetOwner($sidType).Value -notin $allowedOwners) { throw 'untrusted owner' }
    # A null DACL allows all access. This data also covers ACLs the rule enumerator cannot represent.
    $raw = [System.Security.AccessControl.RawSecurityDescriptor]::new($acl.GetSecurityDescriptorBinaryForm(), 0)
    if ($null -eq $raw.DiscretionaryAcl) { throw 'missing DACL' }
    foreach ($ace in $raw.DiscretionaryAcl) {
        if ([int]$ace.AceFlags -band [int][System.Security.AccessControl.AceFlags]::InheritOnly) { continue }
        if (($ace -isnot [System.Security.AccessControl.QualifiedAce]) -or
            ($ace.AceQualifier -eq [System.Security.AccessControl.AceQualifier]::AccessAllowed -and
             $ace.SecurityIdentifier.Value -ne 'S-1-3-4' -and
             $ace.SecurityIdentifier.Value -notin $allowedOwners -and
             ($ace.AccessMask -band ([int]$mask -bor 0x50000000)))) { throw 'untrusted access' }
    }
}

function Check-Children($folder) {
    foreach ($child in Get-ChildItem -Force -LiteralPath $folder.FullName) {
        if ($child.PSIsContainer) {
            Check-Item $child $owners $writeRights
            Check-Children $child
        } else {
            Check-Item $child $owners ($writeRights -bor $rights::ReadData)
        }
    }
}

$target = Get-Item -Force -LiteralPath $env:STACKPAD_ACL_PATH
if (!$target.PSIsContainer -or $target.FullName -notmatch '^[A-Za-z]:\\') { throw 'local path required' }
for ($ancestor = $target.Parent; $null -ne $ancestor; $ancestor = $ancestor.Parent) {
    Check-Item $ancestor $ancestorOwners $replaceRights
}
Check-Item $target $owners $writeRights
if ($env:STACKPAD_ACL_MODE -eq 'replace') {
    $acl = [IO.Directory]::GetAccessControl($target.FullName)
    $acl.SetSecurityDescriptorSddlForm("D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;$user)",
        [System.Security.AccessControl.AccessControlSections]::Access)
    [IO.Directory]::SetAccessControl($target.FullName, $acl)
    Check-Item $target $owners $writeRights
}
Check-Children $target
"""


def restrict_directory_acl(path: Path, *, replace=False):
    if os.name != 'nt':
        return
    try:
        encoded = base64.b64encode(_ACL_SCRIPT.encode('utf-16-le')).decode('ascii')
        powershell = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
        subprocess.run(
            [str(powershell), '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded],
            env={**os.environ, 'STACKPAD_ACL_PATH': str(path), 'STACKPAD_ACL_MODE': 'replace' if replace else 'verify'},
            check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=120,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
    except (OSError, subprocess.SubprocessError):
        raise ValueError('다른 사용자가 쓸 수 있는 폴더에는 저장할 수 없습니다. NTFS 권한을 제한할 수 있는 폴더를 선택해 주세요.') from None


def resolve_data_dir(bootstrap):
    bootstrap = Path(bootstrap).absolute()
    bootstrap.mkdir(parents=True, exist_ok=True)
    restrict_directory_acl(bootstrap, replace=True)
    pointer = bootstrap / 'storage-location.json'
    if not pointer.exists():
        return bootstrap.resolve()
    data = json.loads(pointer.read_text('utf-8'))
    path = Path(data['path'])
    if not path.is_absolute() or not path.is_dir():
        raise ValueError('설정과 로그 저장 폴더를 확인해 주세요.')
    if path != bootstrap:
        restrict_directory_acl(path, replace=True)
    if not (path / 'config.json').is_file():
        raise ValueError('설정과 로그 저장 폴더를 확인해 주세요.')
    return path.resolve()


class StorageLocation:
    def __init__(self, engine, sessions, pointer, widget_tokens=None):
        self.engine = engine
        self.sessions = sessions
        self.pointer = Path(pointer)
        self.widget_tokens = widget_tokens
        self.selection_lock = threading.Lock()

    def change(self, folder):
        target = Path(folder)
        if not target.is_absolute() or not target.is_dir():
            raise ValueError('존재하는 폴더의 전체 경로를 선택해 주세요.')
        target = target.absolute()
        engine = self.engine
        widget_lock = self.widget_tokens.lock if self.widget_tokens else contextlib.nullcontext()
        with engine.lock, self.sessions.lock, widget_lock:
            source = engine.data_dir.resolve()
            if target == source:
                return str(source)
            if target.is_relative_to(source) or source.is_relative_to(target):
                raise ValueError('현재 저장 폴더와 겹치지 않는 별도의 빈 폴더를 선택해 주세요.')
            old_output = sys.stderr
            new_output = None
            try:
                if any(target.iterdir()):
                    raise ValueError('기존 파일을 보존할 수 있도록 빈 폴더를 선택해 주세요.')
                restrict_directory_acl(target, replace=True)
                if any(target.iterdir()):
                    raise ValueError('기존 파일을 보존할 수 있도록 빈 폴더를 선택해 주세요.')
                with tempfile.TemporaryFile(dir=target):
                    pass
                shutil.copytree(source, target, dirs_exist_ok=True, ignore=shutil.ignore_patterns('storage-location.json', '*.tmp'))
                moved = copy.deepcopy(engine.config)
                for service in moved['services']:
                    if service.get('kind', 'local') == 'local' and engine.owned(service):
                        service['runtime']['log_source'] = service['runtime'].get('log_source') or str(engine.latest_service_log(service['id']))
                new_config = target / 'config.json'
                temporary = new_config.with_suffix('.tmp')
                temporary.write_text(json.dumps(moved, ensure_ascii=False, indent=2), 'utf-8')
                temporary.replace(new_config)
                if getattr(old_output, 'name', None):
                    try:
                        old_path = Path(old_output.name)
                        if old_path.is_relative_to(source):
                            dest = target / old_path.relative_to(source)
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            new_output = dest.open('a', encoding='utf-8', buffering=1)
                    except Exception:
                        pass
                pointer_temp = self.pointer.with_suffix('.tmp')
                pointer_temp.write_text(json.dumps({'path': str(target)}, ensure_ascii=False), 'utf-8')
                pointer_temp.replace(self.pointer)
            except OSError:
                if new_output is not None:
                    new_output.close()
                raise ValueError('저장 폴더를 변경하지 못했습니다. 기존 위치와 데이터는 유지됩니다. 쓰기 권한과 여유 공간을 확인한 뒤 빈 폴더를 선택해 주세요.') from None
            engine.data_dir = target
            engine.logs = target / 'logs'
            engine.path = new_config
            engine.config = moved
            self.sessions.path = target / 'sessions.json'
            # Packaged engines have a file-backed stderr. Test clients keep their own streams.
            if new_output is not None:
                for logger in [logging.getLogger(), *[v for v in logging.Logger.manager.loggerDict.values() if isinstance(v, logging.Logger)]]:
                    for handler in logger.handlers:
                        if isinstance(handler, logging.StreamHandler) and handler.stream is old_output:
                            handler.setStream(new_output)
                if sys.stdout is old_output:
                    sys.stdout = new_output
                sys.stderr = new_output
                old_output.close()
            return str(target)
