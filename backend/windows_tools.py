"""Full paths of the Windows programs the engine runs, so a same-named file elsewhere is never picked up."""
import os
from pathlib import Path

SYSTEM32 = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32'
POWERSHELL = str(SYSTEM32 / 'WindowsPowerShell/v1.0/powershell.exe')
