"""Fixed local capture contract; no user-settable enable, consent or path knobs."""
from datetime import datetime,timezone
import base64
import ctypes
import json
import os
from pathlib import Path
import subprocess

from .errors import LLMError
from .debug_trace import checked_directory, private_directory

from agentic_rag.debug_run import DEBUG_ROOT


def check_local_runtime(root):
    root=Path(root).absolute()
    if any(os.environ.get(k) for k in ('SSH_CONNECTION','SSH_CLIENT','SSH_TTY','CI','GITHUB_ACTIONS')):
        raise LLMError('DEBUG_CAPTURE_UNSAFE')
    for p in (root,*root.parents):
        if p.is_symlink() or (p.exists() and getattr(p.stat(),'st_file_attributes',0)&0x400):
            raise LLMError('DEBUG_CAPTURE_UNSAFE')
    if os.name=='nt':
        if ctypes.windll.kernel32.GetDriveTypeW(str(root.resolve().anchor))!=3:
            raise LLMError('DEBUG_CAPTURE_UNSAFE')
    elif not hasattr(os,'getuid') or os.getuid()==0:
        raise LLMError('DEBUG_CAPTURE_UNSAFE')


def check_private(paths):
    """Validate private directory ownership/DACL; never output ACLs or identity."""
    if os.name!='nt':
        for path in paths:
            stat=path.stat()
            if stat.st_uid!=os.getuid() or stat.st_mode&0o077:raise LLMError('DEBUG_CAPTURE_UNSAFE')
        return
    script="""
$ErrorActionPreference='Stop'
$sid=[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
if($sid -in @('S-1-5-18','S-1-5-19','S-1-5-20')) { exit 1 }
foreach($p in (ConvertFrom-Json $env:ARP_CAPTURE_CHECK_PATHS)) {
 $acl=Get-Acl -LiteralPath $p
 if(!$acl.AreAccessRulesProtected) { exit 1 }
 $owner=$acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value
 if($owner -ne $sid) { exit 1 }
 foreach($rule in $acl.GetAccessRules($true,$true,[System.Security.Principal.SecurityIdentifier])) {
  if($rule.AccessControlType -eq 'Allow' -and $rule.IdentityReference.Value -notin @($sid,'S-1-5-18')) { exit 1 }
 }
}
exit 0
"""
    env={k:v for k,v in os.environ.items() if k.upper() in {'SYSTEMROOT','WINDIR','PATH','TEMP','TMP'}}
    env['ARP_CAPTURE_CHECK_PATHS']=json.dumps([str(p) for p in paths])
    result=subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-EncodedCommand',
        base64.b64encode(script.encode('utf-16le')).decode()],env=env,stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,timeout=15,creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:raise LLMError('DEBUG_CAPTURE_UNSAFE')


def secure_capture(trace):
    """Before any HTTP request: fixed local disk, private base/owner/run, writable."""
    try:
        check_local_runtime(trace.root)
        checked_directory(trace.root,DEBUG_ROOT)
        trace._prepare()
        check_private([trace.owner,trace.run_path,trace.path])
        trace._write('capture_ready.json',dict(format='local-capture-v1',timestamp=datetime.now(timezone.utc).isoformat()))
        if trace.records.get('capture_ready.json')!='SAVED':raise LLMError('DEBUG_CAPTURE_UNSAFE')
        trace.manifest()
    except Exception:
        raise LLMError('DEBUG_CAPTURE_UNSAFE') from None
