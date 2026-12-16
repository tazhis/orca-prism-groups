"""Keep edits bound to the mesh returned by the host, including on retry."""
from test_core import p, project
from unittest import TestCase, mock
from pathlib import Path
from types import SimpleNamespace as NS
import base64
import tempfile
import zipfile
import zlib


class Saving(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        with project() as z:
            self.data = z.fp.getvalue()
        plater = NS(project_path=lambda: '', model=lambda: NS(objects=lambda: [7]),
                    export_3mf_copy=lambda path: Path(path).write_bytes(self.data))
        host = mock.patch.object(p, 'orca', NS(host=NS(plater=lambda: plater)))
        host.start()
        self.addCleanup(host.stop)
        self.studio = p.Studio(self.folder)
        self.send = self.studio.handle
        self.request = dict(action='list', request='page-1')
        self.assertIn('project', self.send(self.request))
        m = self.send(dict(action='mesh', object=1, stream=True))
        while 'progress' in m:
            m = self.send(dict(action='next'))
        self.assertEqual(m.get('object'), 1, m)
        self.key = m['key']
        self.raw = bytes([14, 0, 0, 0, 0])
        self.payload = dict(object=0, key=self.key, labels=base64.b64encode(self.raw[:4]).decode(),
                            mask='AA==', tree='', folder=temp.name, filename='ההה.3mf')

    def test_empty_selection(self):
        self.assertTrue(self.send(self.request)['duplicate'])
        self.assertIn('draft', self.send(dict(self.payload, action='draft', serial=5)))
        self.assertTrue(self.studio.session_file(True).exists())
        self.assertIn('ok', self.send(dict(self.payload, action='save')))
        self.assertIn('saved', self.send(dict(self.payload, action='restore')))
        result = self.send(dict(self.payload, action='apply'))
        self.assertIn('ok', result, result)
        with zipfile.ZipFile(self.folder / self.payload['filename']) as z:
            packed = p.read_member(z, self.key, 1)
            self.assertEqual(zlib.decompress(packed[36:]), self.raw)

    def test_wrong_model(self):
        for change in (dict(key='other'), dict(object=2)):
            result = self.send(dict(self.payload, action='apply', **change))
            self.assertIn('error', result)
        self.assertFalse(list(self.folder.glob('*.3mf')))

    def test_geometry_change(self):
        with project() as src, zipfile.ZipFile(self.folder/'other.zip','w') as dest:
            for name in src.namelist():
                dest.writestr(name,src.read(name).replace(b'y="1"', b'y="2"'))
        self.data = (self.folder/'other.zip').read_bytes()
        result = self.send(dict(self.payload,action='apply'))
        self.assertIn('Model changed',result['error'])
        self.assertFalse(list(self.folder.glob('*.3mf')))

