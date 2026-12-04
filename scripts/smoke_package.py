"""Build/install in a temporary directory and execute outside the source tree.

No dependency downloads. CI must install setuptools, wheel and pyyaml first.
"""
from pathlib import Path
import os
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def run(args, **kwargs):
    subprocess.run(args, check=True, **kwargs)


with tempfile.TemporaryDirectory(prefix='scribe-package-') as temp:
    out = Path(temp)
    run([sys.executable, '-m', 'pip', 'wheel', '--no-deps', '--no-build-isolation', '--no-index', '--wheel-dir', str(out), str(ROOT)], cwd=out)
    wheel = next(out.glob('unicare_scribe-*.whl'))
    target = out / 'installed'
    run([sys.executable, '-m', 'pip', 'install', '--no-index', '--no-deps', '--no-compile', '--target', str(target), str(wheel)], cwd=out)
    env = dict(os.environ, PYTHONPATH=str(target), PYTHONDONTWRITEBYTECODE='1')
    script = out / 'smoke.py'
    script.write_text('''
import json
import threading
from pathlib import Path
from urllib.request import Request,urlopen
from unicare_scribe.server import Server
from unicare_scribe.workflow import Workflow
from unicare_scribe.storage import Store

root=Path(__file__).parent
flow=Workflow(Store(root/'drafts.sqlite3'),root/'installed/share/unicare-scribe')
account={'token':'x'*40,'tenant_id':'h','doctor_id':'d','doctor_name':'test','department':'test'}
server=Server(('127.0.0.1',0),flow,[account])
thread=threading.Thread(target=server.serve_forever,daemon=True)
thread.start()
try:
    url='http://127.0.0.1:'+str(server.server_port)
    with urlopen(url) as r:
        assert b'app.js' in r.read()
    request=Request(url+'/api/drafts',data=json.dumps({'case_label':'test'}).encode(),headers={'Content-Type':'application/json','Authorization':'Bearer '+account['token'],'Idempotency-Key':'create'})
    with urlopen(request) as r:
        assert json.load(r)['state']=='review'
finally:
    server.shutdown()
    server.server_close()
    thread.join()
print('Installed package: assets, service startup and authenticated request OK')
''')
    run([sys.executable, str(script)], cwd=out, env=env)
