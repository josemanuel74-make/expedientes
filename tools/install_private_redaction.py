"""Install the loopback gateway and authenticated SSH channel to the school app."""

import argparse
import json
import os
from pathlib import Path
import plistlib
import secrets
import shlex
import shutil
import subprocess
import sys


REMOTE_CONFIG = '''
import json,os,sys,tempfile
from pathlib import Path
values=json.load(sys.stdin)
path=Path('/home/guardias/expedientes/.env')
lines=[line for line in path.read_text().splitlines() if line.partition('=')[0].strip() not in values]
lines.extend(k+'='+v for k,v in values.items())
with tempfile.NamedTemporaryFile(mode='w',dir=path.parent,delete=False) as out:
    out.write('\\n'.join(lines)+'\\n');name=out.name
os.replace(name,path)
print('Canal privado configurado en la app.')
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--identity', type=Path, required=True)
    parser.add_argument('--host', default='guardias@rondador.iesleopoldoqueipo.com')
    activation = parser.add_mutually_exclusive_group()
    activation.add_argument('--enable', action='store_true')
    activation.add_argument('--disable', action='store_true')
    args = parser.parse_args()
    root = Path(__file__).resolve().parent.parent
    support = Path.home() / 'Library/Application Support/ExpedientesTeamsSync'
    runtime = support / 'private-redaction'
    (runtime / 'tools').mkdir(mode=0o700, parents=True, exist_ok=True)
    (runtime / 'disciplinarios').mkdir(mode=0o700, exist_ok=True)
    for relative in ('tools/private_redaction_gateway.py', 'disciplinarios/redaction.py'):
        shutil.copy2(root / relative, runtime / relative)
    config_path = support / 'redaction-config.json'
    config = json.loads(config_path.read_text()) if config_path.exists() else {'token': secrets.token_urlsafe(48), 'port': 11437}
    descriptor = os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, 'w') as stream:
        json.dump(config, stream)
    config_path.chmod(0o600)
    domain = f'gui/{os.getuid()}'
    identity = str(args.identity.expanduser().resolve(strict=True))
    tunnel = ['/usr/bin/ssh', '-N', '-T', '-p', '50113', '-i', identity,
              '-o', 'BatchMode=yes', '-o', 'ExitOnForwardFailure=yes', '-o', 'ConnectTimeout=15',
              '-o', 'ServerAliveInterval=30', '-o', 'ServerAliveCountMax=2',
              '-R', '127.0.0.1:18017:127.0.0.1:11437', args.host]
    services = {
        'private-redaction': [str(Path(sys.executable).resolve()), str(runtime / 'tools/private_redaction_gateway.py'), str(config_path)],
        'private-redaction-tunnel': tunnel,
    }
    for suffix, command in services.items():
        label = 'es.edumelilla.expedientes-' + suffix
        service = domain + '/' + label
        path = Path.home() / 'Library/LaunchAgents' / (label + '.plist')
        if subprocess.run(['/bin/launchctl', 'print', service], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
            subprocess.run(['/bin/launchctl', 'bootout', service], check=True)
        data = {'Label': label, 'ProgramArguments': command, 'WorkingDirectory': str(runtime),
                'RunAtLoad': True, 'KeepAlive': True, 'ThrottleInterval': 30,
                'StandardOutPath': str(support / (suffix + '.log')),
                'StandardErrorPath': str(support / (suffix + '-error.log'))}
        with path.open('wb') as stream:
            plistlib.dump(data, stream)
        path.chmod(0o600)
        subprocess.run(['/bin/launchctl', 'bootstrap', domain, str(path)], check=True)
    command = 'cd /home/guardias/expedientes && .venv/bin/python -c ' + shlex.quote(REMOTE_CONFIG)
    values = {'DISCIPLINE_REDACTION_URL': 'http://127.0.0.1:18017', 'DISCIPLINE_REDACTION_TOKEN': config['token']}
    if args.enable or args.disable:
        values['DISCIPLINE_REDACTION_ENABLED'] = 'true' if args.enable else 'false'
    subprocess.run(['/usr/bin/ssh', '-p', '50113', '-i', identity, '-o', 'BatchMode=yes', args.host, command],
                   input=json.dumps(values).encode(), check=True, timeout=30)
    print('Pasarela privada y tunel instalados. No se ha abierto ningun puerto publico.')


if __name__ == '__main__':
    main()
