"""Private new directories, atomic generated artifacts and bounded reads."""
from contextlib import contextmanager
import ctypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import uuid

from .records import HistoryError


def checked_path(value, *, must_exist=False):
    if str(value).replace('/', '\\').startswith('\\\\'):
        raise HistoryError('network_or_device_path_refused')
    path = Path(value).absolute()
    if os.name == 'nt':
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.GetDriveTypeW.argtypes = [ctypes.c_wchar_p]
        kernel.GetDriveTypeW.restype = ctypes.c_uint
        if kernel.GetDriveTypeW(path.anchor) == 4:
            raise HistoryError('network_drive_refused')
    for part in (path, *path.parents):
        if part.is_symlink() or (hasattr(part, 'is_junction') and part.is_junction()):
            raise HistoryError('reparse_path_refused')
        if part.exists() and getattr(part.lstat(), 'st_file_attributes', 0) & 0x400:
            raise HistoryError('reparse_path_refused')
    return path.resolve(strict=must_exist)


def output_path(value, *, account=None):
    path = checked_path(value)
    if path.is_relative_to(Path(__file__).resolve().parents[2]):
        raise HistoryError('skill_directory_output_refused')
    if path == Path(path.anchor) or path == Path.home() or len(path.parts) < 3:
        raise HistoryError('broad_output_path_refused')
    for part in (path, *path.parents):
        if (part / '.git').exists():
            raise HistoryError('git_output_refused')
        if part.name.casefold().startswith(('onedrive', 'dropbox', 'googledrive', 'icloud')):
            raise HistoryError('sync_output_refused')
    if account and (path.is_relative_to(account) or account.is_relative_to(path)):
        raise HistoryError('source_output_overlap')
    return path


def _windows_acl(path, *, set_new=False):
    # Only called on a just-created output directory, or to check an existing run.
    # No command interpolation and no shell-built file operation.
    prefix = r'''
$ErrorActionPreference = 'Stop'
Import-Module (Join-Path $PSHOME 'Modules/Microsoft.PowerShell.Security/Microsoft.PowerShell.Security.psd1') -ErrorAction Stop
$p = $env:WECHAT_HISTORY_ACL_DIR
$sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
$system = [System.Security.Principal.SecurityIdentifier]::new('S-1-5-18')
'''
    install = r'''
$acl = [System.Security.AccessControl.DirectorySecurity]::new()
$acl.SetOwner($sid)
$acl.SetAccessRuleProtection($true, $false)
foreach ($identity in @($sid, $system)) {
  $rule = [System.Security.AccessControl.FileSystemAccessRule]::new($identity, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
  $acl.AddAccessRule($rule)
}
Set-Acl -LiteralPath $p -AclObject $acl
'''
    check = r'''
$acl = Get-Acl -LiteralPath $p
$allowed = @($sid.Value, $system.Value)
$rules = @($acl.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier]))
if ($rules.Count -lt 1) { throw 'Empty ACL' }
foreach ($rule in $rules) {
  if ($rule.AccessControlType -ne 'Allow' -or $rule.IdentityReference.Value -notin $allowed) { throw 'Unexpected access rule' }
}
if (-not ($rules | Where-Object { $_.IdentityReference.Value -eq $sid.Value -and ($_.FileSystemRights -band [System.Security.AccessControl.FileSystemRights]::FullControl) -eq [System.Security.AccessControl.FileSystemRights]::FullControl })) { throw 'Missing owner access' }
'''
    script = prefix + (install if set_new else '') + check
    if set_new:
        script += "\nif (-not $acl.AreAccessRulesProtected) { throw 'DACL inheritance not protected' }\n"
    # Pass the whole trusted script as one argument. Streaming multiline blocks
    # through `-Command -` can stop before later statements in Windows PowerShell.
    script += "\n[Console]::Out.Write('WECHAT_ACL_OK')\n"
    shell = shutil.which('pwsh.exe') or shutil.which('powershell.exe')
    if not shell:
        raise HistoryError('private_acl_shell_unavailable')
    # A PS7 parent's module path can break built-in Security autoload in PS5.
    # Windows environment names are case-insensitive, including uppercase keys.
    environment = {key: value for key, value in os.environ.items()
                   if key.casefold() != 'psmodulepath'}
    environment['WECHAT_HISTORY_ACL_DIR'] = str(path)
    result = subprocess.run([shell, '-NoProfile', '-NonInteractive', '-Command', script],
        text=True, encoding='utf-8', errors='replace', capture_output=True,
        timeout=20, env=environment, check=False)
    if result.returncode or result.stdout.strip() != 'WECHAT_ACL_OK':
        raise HistoryError('private_acl_setup_or_check_failed')


def private_directory(path):
    path = output_path(path)
    path.mkdir(parents=True, exist_ok=False)
    if os.name == 'nt':
        _windows_acl(path, set_new=True)
    else:
        path.chmod(0o700)
    return path


def require_private(path):
    path = checked_path(path, must_exist=True)
    if os.name == 'nt':
        _windows_acl(path)
    elif path.stat().st_mode & 0o077:
        raise HistoryError('output_permissions_not_private')


def relative_file(root, relative):
    if not isinstance(relative, str) or not relative or '\\' in relative or ':' in relative:
        raise HistoryError('unsafe_artifact_path')
    part = Path(relative)
    if part.anchor or part.is_absolute() or '..' in part.parts:
        raise HistoryError('unsafe_artifact_path')
    root = checked_path(root, must_exist=True)
    path = checked_path(root / part, must_exist=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise HistoryError('unsafe_artifact_path')
    return path


def json_read(path, limit=128 * 1024 * 1024):
    path = checked_path(path, must_exist=True)
    with path.open('rb') as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise HistoryError('json_size_limit')
    try:
        return json.loads(data)
    except (ValueError, UnicodeError):
        raise HistoryError('invalid_json') from None


def atomic_text(path, text):
    path = Path(path)
    checked_path(path)
    tmp = path.with_name('.' + path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with tmp.open('x', encoding='utf-8', newline='\n') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def atomic_json(path, value):
    atomic_text(path, json.dumps(value, ensure_ascii=False, indent=2))


def digest_file(path):
    with Path(path).open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


@contextmanager
def run_lock(path):
    lock = Path(path) / '.run.lock'
    try:
        with lock.open('x', encoding='ascii') as handle:
            handle.write(str(os.getpid()))
    except FileExistsError:
        raise HistoryError('run_locked_check_other_process_before_removing_lock') from None
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)
