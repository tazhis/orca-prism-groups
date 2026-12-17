from test_core import p, GROUPS, project
import io, tempfile, unittest
from pathlib import Path
from zipfile import ZipFile
from xml.etree import ElementTree as ET


def shared(external, repeated):
    with project() as sample:
        xml = sample.read(p.MODEL).decode()
        config = sample.read(p.PROJECT)
    mesh = xml.split('<resources>')[1].split('</resources>')[0]
    path = ' p:path="/3D/Objects/shared.model"' if external else ''
    ref = f'<component objectid="7"{path}/>'
    other = ref.replace('/>', ' transform="1 0 0 0 1 0 0 0 1 20 0 0"/>')
    root = f'<model xmlns="{p.CORE[1:-1]}" xmlns:p="{p.PRODUCTION[1:-1]}"><resources>'
    assembly = root + ('' if external else mesh)
    for oid in (8, 9):
        assembly += f'<object id="{oid}"><components>{ref if oid==8 else other}{other if repeated and oid==8 else ""}</components></object>'
    assembly += '</resources><build><item objectid="8"/><item objectid="9"/></build></model>'
    stream = io.BytesIO()
    with ZipFile(stream, 'w') as z:
        z.writestr(p.PROJECT, config)
        z.writestr(p.MODEL, assembly)
        if external:z.writestr('3D/Objects/shared.model', xml)
        z.writestr(p.MODEL_SETTINGS, '<config>'+''.join(
            f'<object id="{i}"><metadata key="name" value="Same"/><part id="7"><metadata key="extruder" value="2"/></part></object>'
            for i in (8,9))+'<plate/><plate/></config>')
    return ZipFile(stream)


class Shared(unittest.TestCase):
    def test_isolate(self):
        for external in (True,False):
            for mask in (bytes([2]),bytes([0,2]),bytes([2,0]),bytes([2,1])):
                with self.subTest(external=external, mask=mask), shared(external,len(mask)>1) as z, tempfile.TemporaryDirectory() as folder:
                    project_data=p.read_project(z)
                    self.assertNotEqual(project_data[-1][0]['name'],project_data[-1][1]['name'])
                    mesh,stamp=p.snapshot(z,project_data,1)
                    other=p.snapshot(z,project_data,2)[0]
                    self.assertEqual(len(mesh),len(mask))
                    if GROUPS:
                        edits=p.paint(mesh,mask,{1,2})
                    else:
                        plans=[((1,0,0),0,1,[p.code(i)]) for i in (1,2)]
                        edits=p.paint_mesh(mesh,float('inf'),len(mask),[{},{}],mask,plans,bytes(len(mask)))
                    changes={}
                    p.save_mesh_edits(z,project_data,1,edits,changes)
                    out=Path(folder)/'out.3mf'
                    p.write_copy(z,out,changes)
                    with ZipFile(out) as copy:
                        self.assertIsNone(copy.testzip())
                        saved=p.read_project(copy)
                        new=p.snapshot(copy,saved,1)[0]
                        self.assertEqual(other[0][3:],p.snapshot(copy,saved,2)[0][0][3:])
                        self.assertEqual([v[4] for v in new],[v[4] for v in mesh])
                        for part,slot in zip(new,mask):
                            if slot:self.assertEqual(p.PAINT.search(part[3])[1],p.code(slot).encode())
                            else:self.assertEqual(part[3],mesh[0][3])
                        refs=list(p.component_refs(saved[1],saved[-1][0]))
                        for _,_,_,_,part in refs:self.assertEqual(p.metadata(part,'extruder'),'2')
                        self.assertEqual(len(ET.fromstring(copy.read(p.MODEL_SETTINGS)).findall('plate')),2)
                        self.assertNotEqual(p.scoped_key('same',1,saved[-1]),p.scoped_key('same',2,saved[-1]))
