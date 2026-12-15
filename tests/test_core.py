"""Run with python -m unittest discover -s tests. Only the standard library is needed."""
import array
import base64
import hashlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'prism_groups.py'
GROUPS = SOURCE.exists()
if not GROUPS:
    SOURCE = ROOT / 'prism_paint_any.py'
spec = importlib.util.spec_from_file_location('plugin', SOURCE)
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)

def project():
    stream = io.BytesIO()
    xml = f"""<model xmlns="{p.CORE[1:-1]}" unit="millimeter"><resources>
    <object type="model" id = '7'><mesh><vertices>
    <vertex x="0" y="0" z="0"/><vertex z='0' y='0' x = '1'/>
    <vertex x="0" y="1" z="0"/></vertices><triangles>
    <triangle v3='2' v1 = "0" v2='1' paint_color = '4'/>
    </triangles></mesh></object></resources><build><item objectid="7"/></build></model>"""
    with ZipFile(stream, 'w') as z:
        z.writestr(p.MODEL, xml)
        z.writestr(p.MODEL_SETTINGS, '<config><object id="7"/></config>')
        z.writestr(p.PROJECT, json.dumps(dict(filament_colour=['#000000','#FFFFFF'],
                   filament_type=['PLA','PLA'],filament_settings_id=['A','B'])))
        z.writestr('Metadata/untouched.txt', 'original')
    return ZipFile(stream)


class Core(unittest.TestCase):
    def test_roundtrip(self):
        with project() as z, tempfile.TemporaryDirectory() as tmp:
            project_data = p.read_project(z)
            mesh = list(p.parts(z, project_data, 1))
            name, start, end, data, vs = mesh[0]
            self.assertEqual(vs, [(0,0,0),(1,0,0),(0,1,0)])
            tri = p.TRI.search(data)[0]
            self.assertEqual(p.vertices_of(tri,vs), tuple(vs))
            self.assertEqual(p.PAINT.search(tri)[1], b'4')
            payload = p.rewrite_faces(data, lambda m:p.PAINT.sub(b' paint_color="8"',m[0]))
            original = z.read(name)
            path = p.save_destination(tmp, 'test')
            p.write_copy(z,path,{name:original[:start]+payload+original[end:]})
            with ZipFile(path) as saved:
                self.assertIsNone(saved.testzip())
                self.assertEqual(saved.read('Metadata/untouched.txt'),b'original')
                self.assertEqual(p.PAINT.search(saved.read(name))[1],b'8')
                self.assertEqual(list(p.parts(saved,p.read_project(saved),1))[0][4],vs)
            with self.assertRaises(p.PaintError):
                p.write_copy(z,path,{})
            self.assertEqual(z.read(name),original)

    def test_bad_triangle(self):
        for tri in [b'<triangle v1="0" v2="1" v3="9"/>',b'<triangle v1="0" v1="1" v3="2"/>']:
            with self.assertRaises(p.PaintError):
                p.triangle_indices(tri,[0,1,2])

    def test_group_key(self):
        with project() as z:
            model=p.read_project(z)
            mesh=list(p.parts(z,model,1))
            raw=mesh[0][3]
            expected=hashlib.sha256(base64.b64encode(array.array('I',[0,1,2])))
            expected.update(raw[raw.index(b'<vertices'):raw.index(b'</vertices>')])
            result=p.preview(mesh)
            if GROUPS:
                key=p.geometry_key(mesh,result['topology'])
            else:
                (key,count),_=p.group_identity(mesh,result[3],model[2])
                self.assertEqual(count,1)
            self.assertEqual(key,expected.hexdigest())

    def test_sessions(self):
        raw=array.array('I',[1]).tobytes()+bytes([2])
        good=zlib.compress(raw)
        self.assertEqual(p.inflate(good,1),raw)
        for bad in [b'bad',good[:-1],good+b'junk',zlib.compress(bytes(30)),zlib.compress(bytes(4096)),zlib.compress(b'')]:
            with self.assertRaises(p.PaintError):
                p.inflate(bad,1)
        if GROUPS:
            self.assertEqual(p.check_session(raw,1,{1,2}),raw)
        else:
            self.assertEqual(p.decode_groups(b'PG01'+bytes(32)+good,1),(raw,[]))
            with self.assertRaises(p.PaintError):
                p.decode_groups(b'PG01'+bytes(32)+zlib.compress(bytes(5)),1)

    def test_failure_messages(self):
        with tempfile.TemporaryDirectory() as tmp:
            s=p.Studio(tmp)
            for failure, expected in [(ValueError(),'ValueError'),(MemoryError(),'Not enough memory'),(OSError('disk full'),'disk full')]:
                with patch.object(s,'process',side_effect=failure):
                    result=s.handle({'action':'mesh'})
                self.assertIn(expected,result['error'])
                self.assertIsNone(s.pending)
            self.assertIn('action',s.handle({})['error'])

    def test_budget(self):
        with patch.object(sys,'platform','darwin'),patch.object(p,'mac_available_memory',return_value=8*2**30):
            self.assertAlmostEqual(p.memory_budget(8*2**30),.7*8*2**30)
            self.assertEqual(p.memory_budget(1024),2048)
        with patch.object(sys,'platform','darwin'),patch.object(p,'mac_available_memory',side_effect=OSError()):
            self.assertAlmostEqual(p.memory_budget(None),.7*3*2**30)

    @unittest.skipUnless(sys.platform=='darwin','macOS live memory probe')
    def test_macos(self):
        self.assertGreater(p.mac_available_memory(),0)

class Checkpoints(unittest.TestCase):
    def test_atomic_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            target=Path(tmp)/'saved.groups'
            p.atomic_save(target,b'prior')
            real=tempfile.NamedTemporaryFile
            def broken(**kw):
                f=real(**kw)
                f.write=lambda data: (_ for _ in ()).throw(OSError('write failed'))
                return f
            for error in [patch.object(Path,'replace',side_effect=OSError('rename failed')),
                          patch.object(tempfile,'NamedTemporaryFile',side_effect=broken)]:
                with error, self.assertRaises(OSError):
                    p.atomic_save(target,b'new')
                self.assertEqual(list(Path(tmp).iterdir()),[target])
                self.assertEqual(target.read_bytes(),b'prior')
