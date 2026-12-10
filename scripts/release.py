"""Publish a StackPad GitHub Release with every asset, the Android APK included.

This is the only way to publish. Build first:
  python scripts/build.py --installer      installer, signature and portable zip in release/
  python scripts/build-android.py          signed APK in release/StackPad-Android/
Then, with the release commit pushed:
  python scripts/release.py --notes "..."  (--dry-run checks the assets without publishing)
"""
import argparse
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RELEASE = ROOT / 'release'
REPOSITORY = 'https://github.com/cloim/StackPad'


def output(command):
    return subprocess.run([str(part) for part in command], cwd=ROOT, stdin=subprocess.DEVNULL, check=True,
                          capture_output=True, text=True, encoding='utf-8').stdout.strip()


def apk_version(apk):
    sdk = Path(os.environ.get('ANDROID_HOME') or os.environ.get('ANDROID_SDK_ROOT') or r'D:\AndroidSDK')
    tools = sorted(sdk.glob('build-tools/*/aapt2*'))
    if not tools:
        raise SystemExit('aapt2 not found. Please set ANDROID_HOME.')
    badging = output([tools[-1], 'dump', 'badging', apk])
    return badging.split("versionName='", 1)[1].split("'", 1)[0]


def main():
    parser = argparse.ArgumentParser(description='Publish a StackPad GitHub Release.')
    parser.add_argument('--notes', required=True, help='release notes, also shown by the PC updater')
    parser.add_argument('--dry-run', action='store_true', help='check the assets and write latest.json only')
    args = parser.parse_args()

    version = json.loads((ROOT / 'package.json').read_text('utf-8'))['version']
    tag = f'v{version}'
    installer = RELEASE / f'StackPad_{version}_x64-setup.exe'
    signature = installer.with_name(installer.name + '.sig')
    portable = RELEASE / 'StackPad-Windows-x64-portable.zip'
    apk = RELEASE / 'StackPad-Android/StackPad.apk'

    missing = [str(path) for path in (installer, signature, portable, apk) if not path.is_file()]
    if missing:
        raise SystemExit('Missing release assets:\n  ' + '\n  '.join(missing))
    if apk_version(apk) != version:
        raise SystemExit(f'StackPad.apk is version {apk_version(apk)}, not {version}. Run scripts/build-android.py.')

    latest = RELEASE / 'latest.json'
    latest.write_text(json.dumps({
        'version': version,
        'notes': args.notes,
        'pub_date': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'platforms': {'windows-x86_64': {
            'url': f'{REPOSITORY}/releases/download/{tag}/{installer.name}',
            'signature': signature.read_text('utf-8').strip(),
        }},
    }, ensure_ascii=False, indent=2), 'utf-8')
    assets = [installer, signature, portable, apk, latest]
    if args.dry_run:
        print('Assets ready:', ', '.join(path.name for path in assets))
        return

    head = output(['git', 'rev-parse', 'HEAD'])
    if output(['git', 'status', '--porcelain']) or head != output(['git', 'ls-remote', 'origin', 'refs/heads/main']).split()[0]:
        raise SystemExit('Commit and push main before publishing.')
    # gh uploads every asset to a draft and publishes it afterwards, so a partial release is never the latest one.
    print(output(['gh', 'release', 'create', tag, *assets, '--target', head,
                  '--title', f'StackPad {version}', '--notes', args.notes]))
    published = json.loads(output(['gh', 'release', 'view', tag, '--json', 'assets']))['assets']
    absent = {path.name for path in assets} - {asset['name'] for asset in published}
    if absent:
        raise SystemExit('Published release lacks: ' + ', '.join(sorted(absent)))
    print(f'Published {tag} with {len(published)} assets.')


if __name__ == '__main__':
    main()
