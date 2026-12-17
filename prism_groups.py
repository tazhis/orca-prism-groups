# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Prism Groups"
# description = "Segment curved meshes into editable face groups and assign project filaments."
# version = "0.7.3"
# ///

import json
import math
import posixpath
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile


PROJECT = "Metadata/project_settings.config"
MODEL_SETTINGS = "Metadata/model_settings.config"
MODEL = "3D/3dmodel.model"
RANGES = "Metadata/layer_config_ranges.xml"
CORE = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"
PRODUCTION = "{http://schemas.microsoft.com/3dmanufacturing/production/2015/06}"
IDENTITY = (1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0)
MAX_FILAMENT_SLOTS = 32
import base64, hashlib, array, zlib
class PaintError(ValueError):
    pass


def enabled(value):
    return value in ("1", 1, "true", "True")


def metadata(element, key, default=None):
    node = element.find(f"metadata[@key='{key}']")
    return node.get("value", default) if node is not None else default


def read_project(archive):
    if not {PROJECT, MODEL_SETTINGS, MODEL}.issubset(archive.namelist()):
        raise PaintError("Open an editable project with a printable object in OrcaSlicer.")
    if any(name.lower().endswith(".gcode") for name in archive.namelist()):
        raise PaintError("Open the editable project in Prepare before running the segmentation tool.")
    config = json.loads(archive.read(PROJECT))
    if config.get("printer_technology", "FFF") != "FFF":
        raise PaintError("Select a filament printer before creating the segmentation.")
    colors = config.get("filament_colour", [])
    presets = config.get("filament_settings_id", [])
    types = config.get("filament_type", [])
    if not colors or len(colors) != len(presets) or len(colors) != len(types):
        raise PaintError("The project needs physical filament slots with assigned material presets.")
    mixed = config.get("filament_is_mixed", [])
    filaments = [
        {"id": i + 1, "color": color if re.fullmatch(r"#[0-9a-fA-F]{6}", color) else "#999999",
         "name": presets[i], "material": types[i]}
        for i, color in enumerate(colors)
        if i >= len(mixed) or not enabled(mixed[i])
    ]
    if not filaments:
        raise PaintError("Add one or more physical filament slots in OrcaSlicer and run the tool again.")

    model_xml=archive.read(MODEL)
    if len(model_xml)>16000000:
        # Only assembly references are needed here. Keep mesh XML in the ZIP.
        model_xml=re.sub(rb'<mesh\b[^>]*>.*?</mesh>',b'<mesh/>',model_xml,flags=re.S)
    model=ET.fromstring(model_xml)
    del model_xml
    settings = ET.fromstring(archive.read(MODEL_SETTINGS))
    if model.get("unit", "millimeter") != "millimeter":
        raise PaintError("The project must use millimeters.")

    instances = {}
    for item in model.findall(f"{CORE}build/{CORE}item"):
        if item.get(PRODUCTION + "path"):
            raise PaintError("The project uses an unsupported object reference.")
        instances.setdefault(item.attrib["objectid"], []).append(item)
    objects = []
    for index, (model_id, items) in enumerate(instances.items(), 1):
        obj = settings.find(f"object[@id='{model_id}']")
        if obj is None or not any(item.get("printable", "1") == "1" for item in items):
            continue
        objects.append({"id": index, "model_id": model_id, "items": items, "settings": obj,
                        "name": metadata(obj, "name", f"Object {index}")})
    if not objects:
        raise PaintError("The current project has no printable objects.")
    for obj in objects:
        if len(objects)>1:obj['name']=f"#{obj['id']} · {obj['name']}"
    return config, model, filaments, objects


def transform(node):
    value = node.get("transform")
    matrix = tuple(map(float, value.split())) if value else IDENTITY
    if len(matrix) != 12 or not all(map(math.isfinite, matrix)):
        raise PaintError("The object has an invalid 3MF transform.")
    return matrix


def save_destination(folder, filename):
    directory = Path(folder)
    if not directory.is_absolute() or not directory.is_dir():
        raise PaintError("Choose an existing folder using its full path.")
    name = filename.strip()
    if name.lower().endswith(".3mf"):
        name = name[:-4].rstrip()
    if not name or name.endswith(".") or re.search(r'[<>:"/\\|?*\x00-\x1f]', name):
        raise PaintError("Enter a valid file name without a folder path.")
    target = directory / (name + ".3mf")
    import os
    reserved = os.path.isreserved(target) if hasattr(os.path, 'isreserved') else target.is_reserved()
    if reserved:
        raise PaintError("Choose another file name.")
    if target.exists() or target.is_symlink():
        raise PaintError("That file already exists. Choose a different name.")
    return target


COPY_SUFFIX = "-groups.3mf"


def save_browser(studio, msg):
    reply = {"browser": msg.get("ticket")}
    try:
        if msg["action"] == "saveOptions":
            project = Path(orca.host.plater().project_path() or "Model")
            folder = project.parent if project.is_absolute() else Path.home()
            stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", project.stem).strip() or "Model"
            reply.update(folder=str(folder), home=str(Path.home()), storage=str(studio.storage),
                         filename=stem + COPY_SUFFIX)
        else:
            folder = Path(msg["folder"])
            if not folder.is_absolute():
                raise PaintError("Enter an absolute folder path.")
            folder = folder.resolve(strict=True)
            names = sorted((f.name for f in folder.iterdir() if not f.name.startswith(".") and f.is_dir()),
                           key=str.casefold)
            reply.update(folder=str(folder), up=str(folder.parent), folders=names)
    except Exception as exc:
        reply["problem"] = str(exc) or "Could not open that folder."
    return reply


def write_copy(archive, output, changes):
    try:
        output_file = output.open("xb")
    except FileExistsError:
        raise PaintError("That file already exists. Choose a different name.") from None
    try:
        with output_file, ZipFile(output_file, "w", compression=ZIP_DEFLATED) as result:
            for entry in archive.infolist():
                name = entry.filename
                if name in changes:
                    continue
                if name.endswith("/"):
                    result.writestr(name, b"")
                    continue
                with (archive.open(entry) as incoming,
                      result.open(name, "w", force_zip64=entry.file_size >= 2**30) as outgoing):
                    shutil.copyfileobj(incoming, outgoing)
            for name, data in changes.items():
                result.writestr(name, data)
    except BaseException:
        output.unlink(missing_ok=True)
        raise
    return output


def point(p,m):
    x,y,z=p
    return (x*m[0]+y*m[3]+z*m[6]+m[9],
            x*m[1]+y*m[4]+z*m[7]+m[10],
            x*m[2]+y*m[5]+z*m[8]+m[11])

def component_path(comp):
    rel=comp.get(PRODUCTION+'path')
    return posixpath.normpath(posixpath.join('3D',rel)).lstrip('/') if rel else MODEL


def component_refs(model,obj):
    root=model.find(f"{CORE}resources/{CORE}object[@id='{obj['model_id']}']")
    if root is None:raise PaintError('Missing object in the model resources.')
    comps=root.findall(f'{CORE}components/{CORE}component')
    settings=obj['settings'].findall('part')
    seen={}
    for comp in comps or [None]:
        path,key,local=MODEL,obj['model_id'],IDENTITY
        if comp is not None:
            path,key,local=component_path(comp),comp.get('objectid'),transform(comp)
        candidates=[p for p in settings if p.get('id')==key]
        index=seen.get(key,0)
        seen[key]=index+1
        setting=candidates[min(index,len(candidates)-1)] if candidates else None
        if setting is not None and setting.get('subtype','normal_part')!='normal_part':continue
        yield path,key,local,comp,setting


def scoped_key(key,oid,objects):
    if len(objects)<2:return key
    return hashlib.sha256(f'prism:{oid}:{key}'.encode()).hexdigest()


def save_mesh_edits(z,project,oid,edits,changes):
    """Assign a private resource to each edited use of a shared mesh in the output only."""
    if not edits:return
    import copy,uuid
    from collections import Counter,deque
    _,model,_,objects=project
    obj=next(o for o in objects if o['id']==oid)
    components=list(model.iter(CORE+'component'))
    usage=Counter((component_path(c),c.get('objectid')) for c in components)
    usage.update((MODEL,b.get('objectid')) for b in model.findall(f'{CORE}build/{CORE}item'))
    pending={path:deque(rows) for path,rows in edits.items()}
    patches={}
    replacements={}
    settings=None
    refs=list(component_refs(model,obj))
    remaining=Counter((path,key) for path,key,*_ in refs)
    retained=set()
    source={}
    used=[int(k) for _,k in usage]
    used.extend(int(e.get('id')) for e in model.find(CORE+'resources') if e.get('id'))
    last=max(used,default=0)
    for path,key,_,comp,part in refs:
        start,end,data=pending[path].popleft()
        remaining[path,key]-=1
        if usage[path,key]==1:
            patches.setdefault(path,[]).append((start,end,data))
            continue
        if comp is None:raise PaintError('A build item is also used as a part. Separate that instance in Prepare.')
        if path not in source:
            source[path]=z.read(path)
            last=max(last,max((int(v) for v in re.findall(rb'<object\b[^>]*?\sid\s*=\s*["\x27](\d+)',source[path])),default=0))
        raw=source[path]
        if memoryview(raw)[start:end]==data:
            retained.add((path,key))
            continue
        usage[path,key]-=1
        if settings is None:
            settings=ET.fromstring(z.read(MODEL_SETTINGS))
            target=settings.find(f"object[@id='{obj['model_id']}']")
            original=list(obj['settings'])
            by_index=list(target)
            for node in settings.iter():
                if node.tag in ('object','part') and node.get('id','').isdigit():last=max(last,int(node.get('id')))
        last+=1
        new=str(last)
        replacements[comp]=new
        head,sep,tail=data.partition(b'>')
        head,n=re.subn(rb'(\sid\s*=\s*["\x27])\d+',lambda m:m[1]+new.encode(),head,count=1)
        if n!=1 or not sep:raise PaintError('Cannot isolate the selected mesh.')
        head=re.sub(rb'(\s[\w.-]+:UUID\s*=\s*["\x27])[^"\x27]+',lambda m:m[1]+str(uuid.uuid4()).encode(),head)
        at=raw.rfind(b'</resources>')
        if at<end:raise PaintError('Missing resource table in the model.')
        patches.setdefault(path,[]).append((at,at,head+sep+tail))
        if part is not None:
            old=by_index[original.index(part)]
            if sum(p.get('id')==key for p in original if p.tag=='part')==1 and (remaining[path,key] or (path,key) in retained):
                old=copy.deepcopy(old)
                target.append(old)
            old.set('id',new)
    if any(pending.values()):raise PaintError('Mesh layout changed. Refresh first.')
    if replacements:
        raw=source.get(MODEL) or z.read(MODEL)
        tags=list(re.finditer(rb'<component\s[^>]*>',raw))
        if len(tags)!=len(components):raise PaintError('Cannot match the assembly references.')
        for comp,tag in zip(components,tags):
            if comp not in replacements:continue
            data,n=re.subn(rb'(\sobjectid\s*=\s*["\x27])\d+',lambda m:m[1]+replacements[comp].encode(),tag[0],count=1)
            if n!=1:raise PaintError('Cannot redirect the selected part.')
            patches.setdefault(MODEL,[]).append((tag.start(),tag.end(),data))
        changes[MODEL_SETTINGS]=ET.tostring(settings,encoding='utf-8',xml_declaration=True)
    for path,rows in patches.items():
        view=memoryview(source.pop(path,None) or z.read(path))
        pos=0
        pieces=[]
        for start,end,data in sorted(rows,key=lambda r:r[0]):
            if start<pos:raise PaintError('Overlapping mesh edits. Refresh first.')
            pieces.extend((view[pos:start],data))
            pos=end
        pieces.append(view[pos:])
        changes[path]=b''.join(pieces)



def parts(z,project,oid,stream=False,budget=None):
    cfg,model,fs,objects=project
    obj=next((o for o in objects if o['id']==oid),None)
    if obj is None:raise PaintError('Select an available model and refresh.')
    items=[i for i in obj["items"] if i.get('printable','1')=='1']
    if len(items)!=1 or len(obj['items'])!=1:
        raise PaintError("Make this instance independent in Prepare before painting.")
    build=transform(items[0])
    refs=[row[:3] for row in component_refs(model,obj)]
    for path,key,local in refs:
        if budget and z.getinfo(path).file_size*4>budget:
            raise PaintError('Insufficient free memory for this mesh. Close other applications and refresh.')
        raw=z.read(path)
        for match in re.finditer(rb'<object\s[^>]*?(?<!\S)id\s*=\s*["\x27](\d+)["\x27][^>]*>.*?</object\s*>',raw,re.S):
            if match[1].decode()!=key:continue
            data=match[0]
            simple=re.compile(rb'<vertex\s+x="([^"]+)"\s+y="([^"]+)"\s+z="([^"]+)"\s*/?>')
            def vertices():
                for v in re.finditer(rb'<vertex\s+[^>]*>',data):
                    xyz=simple.fullmatch(v[0])
                    if xyz:
                        coord=(float(xyz[1]),float(xyz[2]),float(xyz[3]))
                    else:
                        attr=dict(re.findall(rb'\s([xyz])\s*=\s*["\x27]([^"\x27]+)["\x27]',v[0]))
                        if len(attr)!=3:raise PaintError('Missing vertex coordinates.')
                        coord=(float(attr[b'x']),float(attr[b'y']),float(attr[b'z']))
                    if not all(map(math.isfinite,coord)):raise PaintError('Invalid vertex coordinates.')
                    if local!=IDENTITY:coord=point(coord,local)
                    yield coord if build==IDENTITY else point(coord,build)
            if budget:
                estimated=(data.count(b'<triangle')-data.count(b'<triangles'))*375+data.count(b'<vertex')*180
                budget-=estimated
                if budget<0:raise PaintError('Not enough free memory for this mesh. Close applications and refresh.')
            verts=[]
            for i,v in enumerate(vertices()):
                verts.append(v)
                if stream and i and not i%60000:yield {'progress':f'Reading vertices · {i:,}'}
            if not verts:raise PaintError("Open a mesh model with no nested assemblies.")
            yield path,match.start(),match.end(),data,verts
            break
        else:raise PaintError('Could not find mesh in the exported 3MF.')


TRI=re.compile(rb'<triangle\s+[^>]*>')
IDX=re.compile(rb'\sv([123])\s*=\s*["\x27](\d+)["\x27]')
PAINT=re.compile(rb'\s+paint_color\s*=\s*["\x27]([^"\x27]*)["\x27]')
def triangle_indices(tag, vs):
    ids = sorted(IDX.findall(tag))
    if len(ids)!=3 or ids[0][0]!=b'1' or ids[1][0]!=b'2' or ids[2][0]!=b'3':
        raise PaintError('A triangle needs exactly one v1, v2 and v3.')
    indices = tuple(int(k) for _,k in ids)
    if max(indices) >= len(vs):
        raise PaintError('A triangle references a missing vertex.')
    return indices


def vertices_of(tag,vs):
    return tuple(vs[i] for i in triangle_indices(tag,vs))


def code(slot):
    if slot<3:return '048'[slot]
    return f'{slot-3:X}C' if slot<=17 else f'{slot-18:X}FC'

def snapshot(z,project,oid):
    cfg,model,fs,objs=project
    mesh=list(parts(z,project,oid))
    return mesh,mesh_stamp(mesh,project)

def mesh_stamp(mesh,project):
    cfg,model,fs,objs=project
    stamp=hashlib.sha256()
    for path,_,_,data,_ in mesh:stamp.update(data)
    stamp.update(ET.tostring(model.find(CORE+'build')))
    for comp in model.iter(CORE+'component'):
        stamp.update(repr((component_path(comp),comp.get('objectid'),transform(comp))).encode())
    stamp.update(str(fs).encode())
    return stamp.hexdigest()



def preview(mesh):
    buf=array.array('f')
    ids=array.array('I')
    painted=bytearray()
    for _,_,_,data,vs in mesh:
        # Weld exact duplicates for adjacency only, never across distinct parts.
        lookup={}
        offset=len(ids)
        local=[lookup.setdefault(v,offset+len(lookup)) for v in vs]
        for tag in TRI.finditer(data):
            old=PAINT.search(tag[0])
            painted.append(int(bool(old and old[1] not in (b'',b'0'))))
            for index in triangle_indices(tag[0],vs):
                buf.extend(vs[index])
                ids.append(local[index])

    if not ids:raise PaintError('Empty model.')
    return dict(prior=base64.b64encode(painted).decode(),mesh=base64.b64encode(buf).decode(),topology=base64.b64encode(ids).decode(),count=len(ids)//3)


def paint(mesh,mask,allowed):
    if not any(mask) or set(mask)-{0}-allowed:raise PaintError('Choose a project filament for at least one group.')
    edits={}
    pos=0
    def replace(m):
        nonlocal pos
        slot=mask[pos]
        pos+=1
        if not slot:return m[0]
        tag=PAINT.sub(b'',m[0])
        at=-2 if tag.endswith(b'/>') else -1
        while at > -len(tag) and tag[at-1:at].isspace():at-=1
        return tag[:at]+b' paint_color="'+code(slot).encode()+b'"'+tag[at:]
    for path,start,end,data,vs in mesh:
        edits.setdefault(path,[]).append((start,end,rewrite_faces(data,replace)))
    if pos!=len(mask):raise PaintError('Face count changed.')
    return edits


def project_scope(path,oid):
    return hashlib.sha256(str((str(path or ''),oid)).encode()).hexdigest()[:20]


def geometry_key(mesh,topology):
    # Independent of project filenames, plate position, paint and material slots.
    key=hashlib.sha256(topology.encode())
    for _,_,_,data,_ in mesh:
        start=data.index(b'<vertices')
        key.update(data[start:data.index(b'</vertices>',start)])
    return key.hexdigest()


def check_session(raw,count,slots):
    if not 5*count<=len(raw)<=29*count or (len(raw)-5*count)%8:
        raise PaintError('Invalid group data size.')
    if set(raw[4*count:5*count])-{0}-slots:
        raise PaintError('Invalid group assignments.')
    ids=memoryview(raw)[:4*count].cast('I')
    if not all(ids) or max(ids)>=4294967295:
        raise PaintError('Invalid group IDs.')
    tree=memoryview(raw)[5*count:].cast('I')
    if any(tree[i] and not 0<tree[i+1]<tree[i] for i in range(0,len(tree),2)):
        raise PaintError('Invalid parent IDs.')
    return raw


def pack_session(msg,count,slots):
    labels=base64.b64decode(msg['labels'],validate=True)
    mask=base64.b64decode(msg['mask'],validate=True)
    if len(labels)!=4*count or len(mask)!=count:raise PaintError('Invalid session size.')
    return check_session(labels+mask+base64.b64decode(msg.get('tree',''),validate=True),count,slots)


def atomic_save(path, packed):
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp:
            if tmp.write(packed) != len(packed):
                raise OSError('Incomplete checkpoint write.')
        Path(tmp.name).replace(path)
    except BaseException:
        try:
            Path(tmp.name).unlink(missing_ok=True)
        except OSError:
            pass  # Keep the original write or replace error.
        raise


def read_member(z,key,count):
    name='Metadata/PrismGroups/'+key+'.json'
    if name not in z.namelist():return
    if z.getinfo(name).file_size>40*count+2048:raise PaintError('Invalid embedded groups.')
    return base64.b64decode(json.loads(z.read(name))['session'],validate=True)


def from_project(z,plater,key,count):
    blob=read_member(z,key,count)
    if blob:return blob
    # The host's temporary export may omit plugin-specific metadata.
    source=Path(plater.project_path() or '')
    if source.is_absolute() and source.suffix.lower()=='.3mf' and source.is_file():
        with ZipFile(source) as original:return read_member(original,key,count)


def error_message(exc):
    if isinstance(exc, MemoryError):
        return "Not enough memory. Close other applications and try again."
    return str(exc).strip() or type(exc).__name__


def mac_available_memory():
    # XNU HOST_VM_INFO64 starts with free, active, inactive and wired page counts.
    # The free count already includes speculative pages. Inactive is an estimate.
    import ctypes as c
    import os
    lib = c.CDLL('/usr/lib/libSystem.B.dylib')
    uint = c.c_uint32
    lib.mach_host_self.restype = uint
    lib.host_statistics64.argtypes = [uint, c.c_int, c.POINTER(uint), c.POINTER(uint)]
    lib.mach_port_deallocate.argtypes = [uint, uint]
    task = uint.in_dll(lib, 'mach_task_self_').value
    stats = (uint * 64)()
    count = uint(len(stats))
    port = lib.mach_host_self()
    if not port:
        return 0
    try:
        if lib.host_statistics64(port, 4, stats, c.byref(count)) or count.value < 4:
            return 0
        return (stats[0] + stats[2]) * os.sysconf('SC_PAGE_SIZE')
    finally:
        lib.mach_port_deallocate(task, port)


def memory_budget(renderer):
    import os, sys
    available = 0
    try:
        if sys.platform == 'darwin':
            available = mac_available_memory()
        elif os.name == 'nt':
            import ctypes
            stats = (ctypes.c_uint64 * 8)()
            stats[0] = ctypes.sizeof(stats)
            if ctypes.WinDLL('kernel32').GlobalMemoryStatusEx(ctypes.byref(stats)):
                available = stats[2]
        elif hasattr(os, 'sysconf'):
            pages = os.sysconf('SC_AVPHYS_PAGES')
            if pages > 0:
                available = pages * os.sysconf('SC_PAGE_SIZE')
    except (ImportError, AttributeError, OSError, ValueError, RuntimeError):
        available = 0
    heap = int(renderer or 2**31)
    return min((available if available > 0 else 3*2**30)*.70, heap*2)


def inflate(data, count):
    if count <= 0:
        raise PaintError('Invalid face count.')
    decoder = zlib.decompressobj()
    try:
        raw = decoder.decompress(data, 29*count+1)
    except zlib.error as exc:
        raise PaintError('Damaged group data.') from exc
    if (not decoder.eof or decoder.unused_data or decoder.unconsumed_tail
            or not 5*count <= len(raw) <= 29*count or (len(raw)-5*count)%8):
        raise PaintError('Damaged group data.')
    return raw


def staged(z,project,oid,msg):
    yield {'progress':'Reading geometry…'}
    budget=memory_budget(msg.get('heap'))
    mesh=[]
    for part in parts(z,project,oid,True,budget):
        if isinstance(part,dict):yield part
        else:mesh.append(part)
    stamp=mesh_stamp(mesh,project)
    count=sum(data.count(b'<triangle')-data.count(b'<triangles') for _,_,_,data,_ in mesh)
    if not count:raise PaintError('No triangles found.')
    if count*375>budget:
        raise PaintError(f'{count:,} triangles need more free memory. Close other applications and refresh.')
    if count<=500000:
        return mesh,stamp,None
    # Preserve source order and hash the same base64 stream as Prism Groups.
    # Every chunk of welded triangle indices is a multiple of three bytes.
    geo=hashlib.sha256()
    old=hashlib.sha256()
    legacy_links=bytearray()
    welded=array.array('I')
    verts=array.array('f')
    prior=bytearray()
    done=0
    for _,_,_,data,vs in mesh:
        lookup={}
        local=array.array('I')
        for i,v in enumerate(vs):
            local.append(lookup.setdefault(v,3*done+len(lookup)))
            if i and not i%100000:yield {'progress':f'Indexing vertices · {i:,} / {len(vs):,}'}
        del lookup
        for match in TRI.finditer(data):
            tag=match[0]
            for j in triangle_indices(tag,vs):
                verts.extend(vs[j])
                welded.append(local[j])
            color=PAINT.search(tag)
            prior.append(int(bool(color and color[1] not in (b'',b'0'))))
            done+=1
            if done%60000==0 or done==count:
                links=base64.b64encode(welded)
                geo.update(links)
                if count<=1000000:
                    old.update(base64.b64encode(verts))
                    legacy_links.extend(links)
                packet=dict(progress=f'Loading faces · {done:,} / {count:,}',total=count,done=done,
                            xyz=base64.b64encode(verts).decode(),links=links.decode())
                packet['painted']=base64.b64encode(prior).decode()
                yield packet
                verts=array.array('f')
                welded=array.array('I')
                prior=bytearray()
    if done!=count:raise PaintError('Triangle count changed during load.')
    for _,_,_,data,_ in mesh:
        start=data.index(b'<vertices')
        geo.update(memoryview(data)[start:data.index(b'</vertices>',start)])
    key=geo.hexdigest()
    old.update(legacy_links)
    old.update(str(project[2]).encode())
    return mesh,stamp,dict(streamed=True,count=count,key=key,legacy=old.hexdigest() if count<=1000000 else 'dense-'+key)


def rewrite_faces(data,edit):
    # Bound temporary replacement lists when saving a dense mesh.
    import io
    out=io.BytesIO()
    start=0
    while start<len(data):
        end=data.find(b'<triangle',start+4194304)
        if end<0:end=len(data)
        out.write(TRI.sub(edit,data[start:end]))
        start=end
    return out.getvalue()

class Studio:
    def __init__(self,storage):
        self.storage=Path(storage)
        self.storage.mkdir(exist_ok=True,parents=True)
        self.cache=None

    def session_file(self,draft=False):
        return self.storage/(self.cache[4]+('-'+self.cache[6]+'.draft' if draft else '.groups'))

    def resume(self,z,plater,manual=False):
        oid,stamp,count,legacy,key,colors,scope=self.cache
        path=self.session_file()
        old=self.storage/(legacy+'.groups')
        draft=self.session_file(True)
        places=[path,old,draft] if manual else [draft,path,old]
        if not manual and not draft.exists():
            try:
                embedded=from_project(z,plater,key,count)
                if not embedded and getattr(self,'original_geo',key)!=key:
                    embedded=from_project(z,plater,self.original_geo,count)
            except (OSError,BadZipFile,PermissionError):
                embedded=None
            if embedded:places.insert(1,embedded)
        for item in places:
            if isinstance(item,bytes):
                data=item
                origin='project'
            else:
                if not item.is_file():continue
                data=item.read_bytes()
                origin='autosave' if item==draft else 'local save'
            if item==old:
                raw=inflate(data,count)
                changed=False
            else:
                if data[:4]!=b'PG01':raise PaintError('Unknown Prism Groups format.')
                raw=inflate(data[36:],count)
                changed=data[4:36]!=colors
                if changed:
                    raw=raw[:4*count]+bytes(count)+raw[5*count:]
            check_session(raw,count,{f['id'] for f in self.fs})
            note='Restored groups from '+origin+'.'
            if changed:note+=' Filament list changed. Saved slot assignments skipped.'
            return dict(saved=base64.b64encode(raw).decode(),note=note)
        if manual:raise PaintError('No local groups saved for this mesh.')
        return {}

    def handle(self,msg):
        action=msg.get('action')
        # A slow plate export can leave retry requests queued behind the first list.
        if action=='list' and msg.get('request'):
            if msg['request']==getattr(self,'list_request',None):
                return {'duplicate':True}
            self.list_request=msg['request']
        if action in ('apply','save','restore','draft') and self.cache:
            oid,_,_,_,key,_,_=self.cache
            if msg.get('key',key)!=key or msg.get('object') not in (None,'',0,'0',oid,str(oid)):
                result={'error':'This selection belongs to another model. Return to the loaded model.'}
                if action=='draft':result.update(draft=msg.get('serial',0),key=msg.get('key'))
                return result
            msg=dict(msg,object=oid)
        if action in ('saveOptions','browseFolder'):return save_browser(self,msg)
        if action=='draft':return self.process_one(msg)
        if action=='cancel':
            if getattr(self,'pending',None):self.pending.close()
            self.pending=None
            self.cache=None
            return {'error':'Loading cancelled. Refresh to reload.'}
        try:
            if action!='next':
                if getattr(self,'pending',None):self.pending.close()
                self.pending=self.process(msg)
            if not getattr(self,'pending',None):return {'error':'Refresh to reload the model.'}
            return next(self.pending)
        except StopIteration as end:
            self.pending=None
            return end.value
        except Exception as e:
            self.pending=None
            return {'error':error_message(e)}

    def process_one(self,msg):
        job=self.process(dict(msg,stream=False))
        try:next(job)
        except StopIteration as end:return end.value
        raise PaintError('Stream required.')

    def process(self,msg):
        if msg.get('action')=='draft':
            try:
                if not self.cache or msg.get('key')!=self.cache[4] or msg.get('object')!=self.cache[0]:
                    raise PaintError('Model changed.')
                raw=pack_session(msg,self.cache[2],{f['id'] for f in self.fs})
                atomic_save(self.session_file(True),b'PG01'+self.cache[5]+zlib.compress(raw,2))
                return {'draft':msg['serial'],'key':self.cache[4]}
            except Exception as e:return {'draft':msg.get('serial',0),'key':msg.get('key'),'error':error_message(e)}
        try:
            action=msg['action']
            if action in ('save','restore'):
                if not self.cache or self.cache[0]!=msg['object']:
                    raise PaintError('Refresh the model first.')
                if action=='restore':return self.resume(None,None,True)
                raw=pack_session(msg,self.cache[2],{f['id'] for f in self.fs})
                packed=b'PG01'+self.cache[5]+zlib.compress(raw,2)
                atomic_save(self.session_file(),packed)
                atomic_save(self.session_file(True),packed)
                return {'ok':'Saved groups locally. '+str(self.session_file()),'checkpoint':True}
            if action=='apply':output=save_destination(msg.get('folder',''),msg.get('filename',''))
            plater=orca.host.plater()
            if not plater.model().objects():raise PaintError("Add an object and a filament in Prepare, then refresh.")
            with tempfile.TemporaryDirectory(dir=self.storage,ignore_cleanup_errors=True) as tmp:
                path=Path(tmp)/'source.3mf'
                plater.export_3mf_copy(str(path))
                with ZipFile(path) as z:
                    project=read_project(z)
                    cfg,_,fs,objs=project
                    if action=='list':
                        self.cache=None
                        self.fs=fs
                        self.loaded=None
                        return {'project':{'spools':fs,'objects':[{'id':o['id'],'name':o['name']} for o in objs],
                                           'height':cfg.get('layer_height','?'),'free':32-len(cfg['filament_colour'])}}
                    oid=msg['object']
                    if fs!=self.fs:raise PaintError("The filament list changed. Refresh first.")
                    large=None
                    if action=='mesh' and msg.get('stream'):
                        mesh,stamp,large=yield from staged(z,project,oid,msg)
                    else:mesh,stamp=snapshot(z,project,oid)
                    if action=='mesh':

                        if large:
                            result=large
                            geo=result['key']
                            legacy=result.pop('legacy')
                        else:
                            result=preview(mesh)
                            key=hashlib.sha256(result['mesh'].encode())
                            key.update(result['topology'].encode())
                            key.update(str(fs).encode())
                            geo=geometry_key(mesh,result['topology'])
                            legacy=key.hexdigest()
                        self.original_geo=geo
                        geo=scoped_key(geo,oid,objs)
                        colors=hashlib.sha256(str(fs).encode()).digest()
                        scope=project_scope(plater.project_path(),oid)
                        self.cache=(oid,stamp,result['count'],legacy,geo,colors,scope)
                        result.update(key=geo,object=oid)
                        try:result.update(self.resume(z,plater))
                        except Exception as e:result['warning']='Could not restore groups. '+error_message(e)
                        return result
                    if action!='apply' or not self.cache:raise PaintError('Load a model first.')
                    if self.cache[:2]!=(oid,stamp):raise PaintError('Model changed. Refresh before exporting.')
                    mask=base64.b64decode(msg['mask'],validate=True)
                    if len(mask)!=self.cache[2]:raise PaintError('Invalid face count.')
                    slots={f['id'] for f in fs if 1<=f['id']<=32}
                    edits=paint(mesh,mask,slots) if any(mask) else {}
                    changes={}
                    packed=None
                    if 'labels' in msg:
                        raw=pack_session(msg,self.cache[2],slots)
                        packed=b'PG01'+self.cache[5]+zlib.compress(raw,2)
                        changes['Metadata/PrismGroups/'+self.cache[4]+'.json']=json.dumps({'session':base64.b64encode(packed).decode()}).encode()
                    elif not edits:raise PaintError('No group data. Refresh the model.')
                    del mesh
                    save_mesh_edits(z,project,oid,edits,changes)
                    edits.clear()
                    result=write_copy(z,output,changes)

            if packed:
                try:
                    atomic_save(self.session_file(True),packed)
                    backup=self.storage/(self.cache[4]+'-'+project_scope(result,oid)+'.draft')
                    atomic_save(backup,packed)
                except OSError:return {'ok':'3MF saved, local backup unavailable. '+str(result)}
            return {'ok':'Saved a 3MF copy with editable Prism groups. '+str(result),'checkpoint':True}
        except Exception as e:
            return {'error':error_message(e)}


PAGE = r'''<!doctype html><html lang="en"><meta charset="UTF-8"><style>
*{box-sizing:border-box}body{margin:0;background:#191b20;color:#f4f6fa;font:13px "Segoe UI",sans-serif;--edge:#3c4049;--mint:#6ce0cb}main{max-width:1550px;margin:auto;padding:18px}header,.row{display:flex;align-items:center;gap:8px}header{margin-bottom:14px}h1{font-size:20px;letter-spacing:-.5px;margin:0 12px 0 0}header:before{content:'';width:26px;height:25px;background:linear-gradient(115deg,#55d9de 20%,#e8f277 40%,#fc9b83 60%,#bf7ff0 80%);clip-path:polygon(50% 0,100% 100%,0 100%)}button,select{font:inherit;color:inherit;background:#30343c;border:1px solid var(--edge);border-radius:7px;padding:8px;cursor:pointer;min-width:0}button:hover{border-color:var(--mint)}button:disabled{opacity:.45;cursor:default}.on{background:#184742;color:#9dfff0;border-color:#4ca99b}input{accent-color:var(--mint);min-width:0}.grow,header select{flex:1}.layout{display:grid;grid-template-columns:minmax(280px,1fr) 330px;gap:14px}.viewer,aside{border:1px solid var(--edge);border-radius:13px;overflow:hidden;background:#23262c}.viewer{position:sticky;top:10px;height:calc(100vh - 125px);min-height:400px;max-height:900px;display:flex;flex-direction:column}.tools{padding:10px;flex-wrap:wrap}.tools button{flex:1}.scene{position:relative;flex:1;overflow:hidden;background:radial-gradient(ellipse at 50% 45%,#373c49,#1c1e24)}canvas{display:block;width:100%;height:100%;position:absolute;touch-action:none;cursor:grab}#ring{display:none;border:1px solid white;box-shadow:0 0 0 1px #1118;border-radius:100%;pointer-events:none;position:absolute;transform:translate(-50%,-50%)}#tip{padding:10px 13px;color:#c3c8d1;min-height:44px}aside{padding:15px}section+section{margin-top:13px;border-top:1px solid var(--edge);padding-top:12px}h3{font-size:12px;margin:0 0 8px;color:#c9cfd8;letter-spacing:.45px}small,.muted{color:#acb5c4;line-height:1.45}#swatches{display:grid;grid-template-columns:1fr 1fr;gap:6px;margin:9px 0}.chip{display:flex;gap:7px;align-items:center;text-align:left;font-size:12px}.dot{width:24px;height:24px;flex:none;border-radius:50%;display:grid;place-items:center;border:1px solid #fff4;font-weight:700;color:white;text-shadow:0 1px 4px #000,0 0 3px black}.chip small{font-size:10px}#ramp{height:30px;border-radius:6px;margin:9px 0;background:#363943}.wide{width:100%}#apply{background:#72e2cd;color:#142b2b;font-weight:700;padding:11px;margin-top:12px}#status{margin:10px 0;color:var(--mint);overflow-wrap:anywhere}#status.err{color:#ffb09d}label{display:flex;align-items:center;gap:5px}#angle{width:125px}#radius{width:94px}#stat{position:absolute;bottom:12px;left:14px;color:#ddd;pointer-events:none}#undo{margin-left:auto}#busy{color:#ffd489}#msg{padding:7px 0;font-size:12px}#hint{margin-top:7px}#height{white-space:nowrap}#active{max-width:150px}@media(max-width:860px){main{padding:8px}.layout{gap:7px;grid-template-columns:minmax(245px,1fr) 277px}aside{padding:10px}button,select{padding:6px}.tools{gap:4px}#height{display:none}}@media(max-width:560px){.layout{display:block}.viewer{position:relative;height:420px;top:0}aside{margin-top:10px}}
#tip{padding:7px 12px 2px;min-height:0;font-size:12px;line-height:1.4}
.viewer .navHelp{font-size:12px;line-height:1.55;color:#b8c3ce;padding:3px 12px 9px}
#view:focus{outline:none}#view:focus-visible{outline:2px solid var(--mint);outline-offset:-2px}
.viewer .scene{min-height:110px}
@media(max-width:860px){.viewer .navHelp{font-size:11px;padding:3px 8px 6px}.viewer{min-height:540px}}
</style><main>
<header><h1>Prism Groups</h1><select id="object" aria-label="Model"></select><small id="height"></small><button id="refresh">Refresh</button></header>
<div id="busy" role="status"></div><div id="loading" hidden style="margin:8px 0"><progress id="progress" max="100" style="width:min(65%,460px);accent-color:#6ce0cb"></progress> <button id="cancelLoad">Cancel loading</button></div><div id="status" role="status"></div>
<style>
#status:empty{display:none}.viewer{height:calc(100vh - 135px)}.tools button{white-space:nowrap}
#stat{background:#151820bf;border-radius:7px;padding:6px 10px}#view{cursor:crosshair}
#swatches{grid-template-columns:repeat(3,1fr)}.chip{padding:6px}.row button{flex:1}
#summary{font-size:17px;margin:7px 0}h3{color:var(--mint)}aside small{display:block;margin-top:6px}
#tip{font-size:12px}header button{flex:none}#status{user-select:text}#detail{width:100%}
</style>
<div class="layout"><div class="viewer">
<div class="row tools"><button id="pick" class="on">Select</button><button id="split">Split in two</button><button id="front">Front</button><button id="home">3D</button><button id="undo">Undo</button></div>
<div class="scene" id="scene"><canvas id="view"></canvas><span id="stat"></span></div>
<div id="tip"></div><div class="navHelp">Shift + drag to rotate · Right-drag to pan · Scroll to zoom<br>F Front &nbsp; · &nbsp; Home 3D &nbsp; · &nbsp; Esc Exit tool &nbsp; · &nbsp; <span id="keyUndo"></span> Undo &nbsp; · &nbsp; <span id="keySave"></span> Save</div></div>
<aside>
<section><h3>01 &nbsp; AUTO SEGMENT</h3>
<label>Detail <input type="range" id="detail" min="0" max="100" value="60"><output id="level">60</output></label>
<button id="run" class="wide">Rebuild groups</button>
<small>Higher detail separates smaller features. Rebuilding keeps assigned colors and resets manual boundaries.</small></section>
<section><h3>02 &nbsp; FACE GROUPS</h3>
<div id="summary"></div><small id="draftInfo" role="status"></small>
<div id="hierarchy" class="muted" style="margin-bottom:7px"></div>
<button class="wide on" id="subdivide">Subdivide selected</button>
<div class="row" style="margin:7px 0"><button id="collapse">Collapse</button><button id="lock">Lock selected</button></div>
<small style="margin-bottom:8px">Select a group, then adjust Detail for local splits. Collapse restores the entire parent. Unlock protected groups before rebuilding.</small>
<div class="row"><button id="merge">Merge selected</button><button id="clear">Deselect</button></div>
<small>Click to select. Shift-click to add or remove. Split by clicking two points in the same group.</small></section>
<section><h3>03 &nbsp; MERGE SMALL GROUPS</h3>
<style>#limits{margin-top:8px;flex-wrap:wrap}#limits input{width:70px;color:white;background:#30343c;border:1px solid #606570;padding:6px;border-radius:5px}#limits label[hidden]{display:none}#summary{font-size:14px}</style>
<div class="row"><select id="criterion" aria-label="Small group rule" class="grow"><option value="faces">Face count</option><option value="area">Surface area</option><option value="both">Both limits</option></select><label><input id="highlight" type="checkbox">Highlight</label></div>
<div class="row" id="limits">
<label id="faceRow">Faces ≤ <input id="maxFaces" type="number" min="1" max="5000" value="3"></label>
<label id="areaRow" hidden>mm² ≤ <input id="maxArea" type="number" min="0.0001" step="any" value="5"></label></div>
<small id="ruleHint"></small>
<div id="counts" style="margin:8px 0"></div>
<div class="row"><button id="review">Next</button><button id="mergePicked">Merge picked</button><button id="autoMerge">Merge all</button></div>
<small>Uses the longest shared boundary with a larger neighbor. Skips painted groups and isolated parts. Gold = selected, mint = target.</small></section>
<section><h3>04 &nbsp; PROJECT FILAMENTS</h3>
<div class="row"><button id="groups" class="on">Groups</button><button id="colors">Paint preview</button></div>
<div id="swatches"></div>
<button id="erase" class="wide">Remove assignment</button>
<small>Click a slot to paint selected groups. Group colors are guides. Gray in Paint preview means unchanged.</small>
<button id="apply" class="wide" disabled>Save 3MF with groups…</button>
<small>No paint required. Reopen the copy as a project in Prism Groups. Orca’s own Save As may strip group data.</small></section>
<div class="row" style="margin-top:9px"><button id="stash" title="Save an explicit checkpoint independently of autosave">Save local checkpoint</button><button id="restore">Restore groups</button></div><small>Save groups keeps a separate checkpoint. Restore groups loads it.</small></aside></div></main>
<style>
#saveAs{background:#20232b;color:#eff3fa;border:1px solid #48505f;border-radius:14px;padding:18px;width:min(530px,95vw);max-height:94vh;overflow:auto;color-scheme:dark}
#saveAs::backdrop{background:#070910ac}
#saveAs h2{font-size:18px;margin:0 0 14px}
#saveAs nav{display:flex;gap:6px;flex-wrap:wrap;margin:8px 0}
#saveAs label{display:block;font-weight:600;margin-top:12px}
#saveAs input{display:block;background:#14161c;border:1px solid #535968;color:inherit;padding:9px;border-radius:6px;width:100%;margin-top:5px;font:inherit}
#saveAs button{font-size:13px;padding:7px 10px}
#saveAs #directories{max-height:26vh;overflow:auto;border-radius:6px;background:#17191f}
#directories button{display:block;background:transparent;border:none;text-align:left;width:100%;overflow-wrap:anywhere}
#directories button:hover,#directories button:focus{background:#30474c}
#saveAs #confirmSave{background:#72e2cd;color:#142b2b;font-weight:bold}
#saveNote{overflow-wrap:anywhere;color:#ffcf96;display:block;margin:8px 0}
</style>
<dialog id="saveAs" aria-labelledby="saveTitle">
<h2 id="saveTitle">Save 3MF copy as…</h2>
<nav><button id="projectFolder">Project folder</button><button id="homeFolder">Home</button><button id="storageFolder">Plugin folder</button></nav>
<label>Folder<input id="saveFolder" autocomplete="off" spellcheck="false"></label>
<nav><button id="browseFolder">Browse folder</button><button id="upFolder" disabled>↑ Parent</button></nav>
<div id="directories"></div>
<label>File name<input id="saveName" autocomplete="off" spellcheck="false"></label>
<small id="saveNote" role="status"></small>
<nav style="justify-content:flex-end"><button id="cancelSave">Cancel</button><button id="confirmSave">Save 3MF</button></nav>
</dialog>
<script>
'use strict';
const $=id=>document.getElementById(id),cv=$('view'),ctx=cv.getContext('2d');
let project,verts,n=0,W,H,depth,hit,shade,pixels,centers,proj,origin,size,graph,labels,mask;
let yaw=-.32,pitch=.22,zoom=1,busy=false,drag=null,selected=new Set(),historyStack=[],first=-1,split=false,paintView=false,current='',dirty=false,groupCount=0;
const palette=[0x51cbbd,0xf6b777,0x9c98fa,0xf07d94,0x82c4f9,0xd2e68a,0xde93df,0x58abc3,0xe6cd98,0x91ddaa,0x9989bf,0xf39f7c,0x7c9ee6];
let lastLabels,colors=[],guide=new Map();
function status(text='',err=false){$('status').textContent=text;$('status').className=err?'err':''}
function edgeIndex(ids,stride,count,adj){
 // Chained buckets store edge indices only. Always compare both endpoints.
 const heads=new Int32Array(2*count+1),next=new Int32Array(3*count);
 return function link(f,k){
  const e=3*f+k,i=f*stride,u=ids[i+k],v=ids[i+(k+1)%3];
  const h=((Math.imul(Math.min(u,v),73856093)^Math.imul(Math.max(u,v),19349663))>>>0)%heads.length;
  for(let ptr=heads[h];ptr;ptr=next[ptr-1]){
   const a=ptr-1,b=Math.floor(a/3),j=stride*b,r=ids[j+a%3],s=ids[j+(a+1)%3];
   if((u===r&&v===s)||(u===s&&v===r)){
    if(adj[a]===-1){adj[a]=f;adj[e]=b}
    else if(adj[a]>=0){
      const t=adj[a]*3;
      for(let p=t;p<t+3;p++)if(adj[p]===b)adj[p]=-1;
      adj[a]=-2
    }
    return
   }
  }
  next[e]=heads[h];heads[h]=e+1
 }
}
let batch=null,stopped=false,building=false;
function memoryHint(){
 const mem=performance.memory;
 return mem?Math.max(1,mem.jsHeapSizeLimit-mem.usedJSHeapSize):Math.min(4096,(navigator.deviceMemory||4)*512)*1048576
}
function showProgress(text,percent){
 $('busy').textContent=text;
 $('loading').hidden=false;
 if(percent==null)$('progress').removeAttribute('value');else $('progress').value=percent
}
$('cancelLoad').onclick=()=>{
 stopped=true;
 $('busy').textContent='Cancelling…';
};
function resetLarge(){
 batch=null;n=0;graph=verts=centers=proj=mask=hit=shade=depth=pixels=null;
 historyStack=[];lastLabels=priorPaint=labels=null;clearTimeout(draftTimer);modelKey="";
 ctx.clearRect(0,0,cv.width,cv.height);
 $('stat').textContent='';
}
function stopLoad(reason){
 resetLarge();building=false;stopped=false;$('loading').hidden=true;
 busy=false;$('refresh').disabled=$('object').disabled=false;
 $('busy').textContent='';document.querySelector('.layout').inert=true;
 status(reason||'Loading cancelled. Refresh to reload.',true)
}
function consume(m){
 if(stopped){
  if(m.progress){orca.postMessage({action:'cancel'});return}
  return stopLoad()
 }
 if(m.progress){
  if(m.xyz){
   if(!batch)batch={count:m.total,verts:new Float32Array(m.total*9),links:new Uint32Array(m.total*3),prior:new Uint8Array(m.total),done:0};
   const v=unpack(m.xyz,Float32Array),l=unpack(m.links,Uint32Array);
   if(batch.done+v.length/9!==m.done||l.length/3!==v.length/9)throw Error('Mesh packet out of order.');
   batch.verts.set(v,batch.done*9);batch.links.set(l,batch.done*3);
   if(m.painted)batch.prior.set(unpack(m.painted,Uint8Array),batch.done);
   batch.done=m.done
  }
  showProgress(m.progress,m.total?65*m.done/m.total:null);
  setTimeout(()=>orca.postMessage({action:stopped?'cancel':'next'}),0);
  return
 }
 if(!batch||batch.done!==m.count)throw Error('Incomplete mesh. Refresh to reload.');
 building=true;const data=batch;batch=null;
 const iter=prepareLarge(data,m);
 function advance(){
  try{
   if(stopped){iter.return();stopLoad();return}
   const until=performance.now()+24;
   do{
    const part=iter.next();
    if(part.done){
     building=false;$('loading').hidden=true;
     receive({...m,streamed:false,mesh:true,prepared:true});return
    }
    showProgress(part.value[0],part.value[1])
   }while(performance.now()<until);
   setTimeout(advance,0)
  }catch(e){stopLoad(e.message)}
 }
 advance()
}
function* prepareLarge(data,m){
 const count=data.count,v=data.verts;
 let lo=[Infinity,Infinity,Infinity],hi=lo.map(x=>-x);
 const mid=new Float32Array(count*3);
 for(let i=0;i<count;i++){
  for(let j=0;j<3;j++){
   const p=i*9+j,x=v[p],y=v[p+3],z=v[p+6];
   lo[j]=Math.min(lo[j],x,y,z);hi[j]=Math.max(hi[j],x,y,z);
   mid[i*3+j]=(x+y+z)/3
  }
  if(i%100000===0)yield ['Measuring surface…',65+5*i/count]
 }
 origin=lo.map((x,i)=>(x+hi[i])/2);size=Math.max(.0001,...hi.map((x,i)=>x-lo[i]));
 centers=mid;verts=v;proj=new Float32Array(v.length);
 priorPaint=data.prior;
 graph=yield* surfaceSteps(data.links,count);
 yield ['Finding face groups…',94];
 if(!m.saved)labels=segment(+$('detail').value);
 yield ['Preparing full resolution…',98];
 n=count
}
let lightFrame=0,restoreTimer=0;
function previewMotion(){
 if(n<=500000)return render();
 if(lightFrame)return;
 lightFrame=requestAnimationFrame(()=>{
  lightFrame=0;if(!n||busy)return;
  const a=Math.cos(yaw),b=Math.sin(yaw),c=Math.cos(pitch),d=Math.sin(pitch),k=.76*zoom*Math.min(W,H)/size;
  const px=pixels.data;px.fill(0);depth.fill(-Infinity);
  const stride=Math.max(1,Math.floor(n/240000));
  for(let t=0;t<n;t+=stride){
   const i=t*3,x=centers[i]-origin[0],y=centers[i+1]-origin[1],z=centers[i+2]-origin[2],v=b*x+a*y;
   const u=Math.floor(W/2+panX+k*(a*x-b*y)),j=Math.floor(H/2+panY-k*(c*z+d*v)),h=d*z-c*v;
   if(u<0||j<0||u>=W-1||j>=H-1)continue;
   const idx=j*W+u;if(h<=depth[idx])continue;depth[idx]=h;
   const l=Math.max(60,Math.min(230,150+155*h/size));
   for(let q=idx;q<=idx+W;q+=W)for(let r=q*4;r<=q*4+4;r+=4){
    px[r]=l*.86;px[r+1]=l;px[r+2]=l*1.06;px[r+3]=255
   }
  }
  ctx.putImageData(pixels,0,0)
 })
}
function finishMotion(){
 clearTimeout(restoreTimer);restoreTimer=0;
 if(lightFrame)cancelAnimationFrame(lightFrame);lightFrame=0;
 if(n>500000&&!busy)render()
}

let listRequest='',requestNumber=0;
const pageToken=Date.now().toString(36)+'-'+Math.random().toString(36).slice(2);
function send(action,extra={}){
 if(busy)return;
 if(action==='list')extra.request=listRequest=pageToken+'-'+(++requestNumber);
 if(action==='mesh'&&!busy){
  stopped=false;resetLarge();showProgress('Reading model…');extra={stream:true,heap:memoryHint()}
 }
 if(busy)return;busy=true;status();document.querySelector('.layout').inert=true;$('object').disabled=true;$('refresh').disabled=true;$('busy').textContent=({mesh:'Preparing the 3D surface…',list:'Reading the current plate…',save:'Saving groups…',restore:'Loading groups…',apply:'Saving editable groups in a new 3MF…'})[action];
 const bound=['save','restore','apply'].includes(action);
 $('apply').disabled=true;orca.postMessage({action,object:Number(bound?current:$('object').value),...(bound?{key:modelKey}:{}),...extra})
}
function encode(arr){if(arr.toBase64)return arr.toBase64();let s='';for(let i=0;i<arr.length;i+=24576)s+=String.fromCharCode(...arr.subarray(i,i+24576));return btoa(s)}
function unpack(str,Type){
 if(Uint8Array.fromBase64)return new Type(Uint8Array.fromBase64(str).buffer);
 let bin=atob(str),bytes=new Uint8Array(bin.length);
 for(let i=0;i<bin.length;i++)bytes[i]=bin.charCodeAt(i);
 return new Type(bytes.buffer)
}
function resize(){
 if(!n)return;
 let r=cv.getBoundingClientRect(),k=Math.min(1,1050/Math.max(r.width,r.height));W=cv.width=Math.max(2,Math.round(k*r.width));H=cv.height=Math.max(2,Math.round(k*r.height));
 hit=new Int32Array(W*H);shade=new Float32Array(n);depth=new Float32Array(hit.length);pixels=ctx.createImageData(W,H);render()
}
function render(){
 if(!n||!hit)return;
 let a=Math.cos(yaw),b=Math.sin(yaw),c=Math.cos(pitch),d=Math.sin(pitch),k=.76*zoom*Math.min(W,H)/size;
 for(let i=0;i<verts.length;i+=3){
 let x=verts[i]-origin[0],y=verts[i+1]-origin[1],z=verts[i+2]-origin[2],v=b*x+a*y;
 proj[i]=W/2+panX+k*(a*x-b*y);proj[i+1]=H/2+panY-k*(c*z+d*v);proj[i+2]=k*(d*z-c*v)}
 hit.fill(-1);depth.fill(-Infinity);
 for(let t=0,i=0;t<n;t++,i+=9){
 let x=proj[i],y=proj[i+1],z=proj[i+2],u=proj[i+3]-x,v=proj[i+4]-y,w=proj[i+5]-z,l=proj[i+6]-x,m=proj[i+7]-y,o=proj[i+8]-z;
 let det=u*m-v*l;if(Math.abs(det)<1e-7)continue;
 let nx=v*o-w*m,ny=w*l-u*o;
 shade[t]=.56+.44*Math.max(0,Math.sign(det)*(-nx*.3-ny*.55+det*.78)/Math.sqrt(nx*nx+ny*ny+det*det));
 let x0=Math.max(0,Math.ceil(x+Math.min(0,u,l))),x1=Math.min(W-1,x+Math.max(0,u,l)),y0=Math.max(0,Math.ceil(y+Math.min(0,v,m))),y1=Math.min(H-1,y+Math.max(0,v,m));
 for(let j=y0;j<=y1;j++)for(let h=x0;h<=x1;h++){
 let p=((h-x)*m-(j-y)*l)/det,q=((j-y)*u-(h-x)*v)/det;if(p<-.00001||q<-.00001||p+q>1.00001)continue;
 let z0=z+w*p+o*q,idx=j*W+h;if(z0>depth[idx]){hit[idx]=t;depth[idx]=z0}
 }}
 draw()
}
function coords(e){let b=cv.getBoundingClientRect();return [(e.clientX-b.left)*W/b.width,(e.clientY-b.top)*H/b.height]}

// Dual graph. Silhouettes and camera position never enter the segmenter.
function surface(ids){const it=surfaceSteps(ids,n);let a;do{a=it.next()}while(!a.done);return a.value}
function* surfaceSteps(ids,n){
 const adj=new Int32Array(3*n).fill(-1),area=new Float32Array(n);
 let link=edgeIndex(ids,3,n,adj),norm=new Float32Array(n*3),total=0,volume=0;
 for(let f=0;f<n;f++){
  if(f%75000===0)yield ['Connecting faces…',70+10*f/n];
  const i=f*3,j=f*9;
  const x=verts[j+3]-verts[j],y=verts[j+4]-verts[j+1],z=verts[j+5]-verts[j+2],
        a=verts[j+6]-verts[j],b=verts[j+7]-verts[j+1],c=verts[j+8]-verts[j+2],
        nx=y*c-z*b,ny=z*a-x*c,nz=x*b-y*a,len=Math.hypot(nx,ny,nz);
  volume+=nx*(verts[j]-origin[0])+ny*(verts[j+1]-origin[1])+nz*(verts[j+2]-origin[2]);
  if(!len)continue;
  total+=area[f]=len;norm[i]=nx/len;norm[i+1]=ny/len;norm[i+2]=nz/len;
  for(let k=0;k<3;k++)link(f,k)
 }
 link=null;
 const strength=new Float32Array(n*3),dist=new Float32Array(n*3),bend=new Float32Array(n);
 let next=norm.slice();
 // Average normals over a local patch to suppress irregular triangle noise.
 for(let pass=0;pass<6;pass++){
  for(let i=0;i<3*n;i+=3){
   if(i%450000===0)yield ['Smoothing surface…',80+1.5*(pass+i/(3*n))];
   let x=3*norm[i],y=3*norm[i+1],z=3*norm[i+2];
   for(let e=i;e<i+3;e++){let j=3*adj[e];if(j<0)continue;x+=norm[j];y+=norm[j+1];z+=norm[j+2]}
   let d=Math.hypot(x,y,z)||1;next[i]=x/d;next[i+1]=y/d;next[i+2]=z/d
  }
  ;[norm,next]=[next,norm]
 }
 for(let e=0;e<adj.length;e++){
  if(e%300000===0)yield ['Measuring curvature…',89+5*e/adj.length];
  let i=e-e%3,j=adj[e]*3;if(j<0)continue;
  let x=centers[j]-centers[i],y=centers[j+1]-centers[i+1],z=centers[j+2]-centers[i+2];
  dist[e]=Math.hypot(x,y,z)||1e-7;
  let dx=norm[j]-norm[i],dy=norm[j+1]-norm[i+1],dz=norm[j+2]-norm[i+2];
  let signed=(volume<0?-1:1)*(dx*x+dy*y+dz*z)/dist[e];
  strength[e]=Math.hypot(dx,dy,dz)*(signed<0?1.65:.62);
  bend[Math.floor(i/3)]+=strength[e]/3
 }
 for(let e=0;e<adj.length;e++)if(adj[e]>=0)
  strength[e]=.4*strength[e]+.6*Math.max(bend[Math.floor(e/3)],bend[adj[e]]);
 return {adj,strength,area,total,dist}
}
// Multi-source geodesic growth. A valley costs more to cross than a smooth surface.
function grow(out,allowed=null,mesh=graph){
 const n=out.length;
 const {adj,strength,dist}=mesh,heap=new Int32Array(n),at=new Int32Array(n).fill(-1),cost=new Float64Array(n).fill(Infinity);
 let len=0;
 function put(f){
  let i=at[f];if(i<0)i=len++;
  while(i){let j=(i-1)>>1;if(cost[heap[j]]<=cost[f])break;at[heap[j]]=i;heap[i]=heap[j];i=j}
  heap[i]=f;at[f]=i
 }
 for(let f=0;f<n;f++)if(out[f]){
  cost[f]=0;
  for(let e=3*f;e<3*f+3;e++)if(adj[e]>=0&&!out[adj[e]]){put(f);break}
 }
 while(len){
  const f=heap[0],last=heap[--len];let i=0;
  if(len){
   while(2*i+1<len){
    let j=2*i+1;if(j+1<len&&cost[heap[j+1]]<cost[heap[j]])j++;
    if(cost[last]<=cost[heap[j]])break;heap[i]=heap[j];at[heap[i]]=i;i=j
   }
   heap[i]=last;at[last]=i
  }
  at[f]=-2;
  for(let e=3*f;e<3*f+3;e++){
   let g=adj[e];if(g<0||at[g]===-2||(allowed&&!allowed(g)))continue;
   let d=cost[f]+dist[e]*(1+Math.pow(strength[e]*14,3));
   if(d<cost[g]){cost[g]=d;out[g]=out[f];put(g)}
  }
 }
}
function segment(detail,mesh=graph){
 const n=mesh.area.length;
 const {adj,strength,area,total}=mesh,limit=.27*Math.pow(.12,detail/100);
 const seen=new Uint8Array(n),stack=new Int32Array(n),out=new Uint32Array(n);
 let id=0;
 for(let f=0;f<n;f++)if(!seen[f]){
  let end=1,sum=0;stack[0]=f;seen[f]=1;
  for(let i=0;i<end;i++){
   let u=stack[i];sum+=area[u];
   for(let e=3*u;e<3*u+3;e++){
    let g=adj[e];if(g<0||seen[g]||strength[e]>limit)continue;
    seen[g]=1;stack[end++]=g
   }
  }
  const keep=mesh===graph ? sum>=total*.002*Math.pow(.02,detail/100)
    : end>=Math.min(2,Math.ceil(n/8))&&sum>=total*.012*Math.pow(.008,detail/100);
  if(keep){
   id++;for(let i=0;i<end;i++)out[stack[i]]=id
  }
 }
 // Keep local passes manageable. Retain the largest seeds by surface area
 // and grow them along the mesh. Disconnected shells stay independent.
 if(mesh!==graph){
  const budget=2+Math.round(22*(detail/100)**2);
  if(id>budget){
   const weights=new Float64Array(id+1);
   for(let f=0;f<n;f++)weights[out[f]]+=area[f];
   const ranked=Array.from({length:id},(_,i)=>i+1).sort((a,b)=>weights[b]-weights[a]);
   const allowed=new Set(ranked.slice(0,budget));
   for(let f=0;f<n;f++)if(!allowed.has(out[f]))out[f]=0
  }
 }
 grow(out,null,mesh);
 // A small disconnected shell may have no seeds. Keep it independent.
 for(let f=0;f<n;f++)if(!out[f]){
  out[f]=++id;let end=1;stack[0]=f;
  for(let i=0;i<end;i++)for(let e=3*stack[i];e<3*stack[i]+3;e++){
   let g=adj[e];if(g>=0&&!out[g]){out[g]=id;stack[end++]=g}
  }
 }
 return out
}

// The cross product in surface() yields twice the physical triangle area.
function formatArea(x){return x>0&&x<.001?'<0.001':x.toLocaleString(undefined,{maximumFractionDigits:3})}
function areaLimit(){const x=$('maxArea').valueAsNumber;return Number.isFinite(x)&&x>=.0001?x:5}
// Destinations cannot be sources in the same pass, so order cannot cause chains.
let priorPaint,proposals=new Map(),inspectId=null;
function faceLimit(){return Math.min(5000,Math.max(1,Math.trunc(+$('maxFaces').value)||1))}
function suggest(){
 const criterion=$('criterion').value,byFace=criterion!=='area',byArea=criterion!=='faces';
 const limit=faceLimit(),maxArea=areaLimit(),counts=new Map(),areas=new Map(),locked=new Set(),edges=new Map();
 const source=id=>(!byFace||counts.get(id)<=limit)&&(!byArea||areas.get(id)<=maxArea);
 const target=id=>(!byFace||counts.get(id)>limit)&&(!byArea||areas.get(id)>maxArea);
 proposals.clear();inspectId=null;
 for(let f=0;f<n;f++){
  const id=labels[f];counts.set(id,(counts.get(id)||0)+1);
  if(byArea)areas.set(id,(areas.get(id)||0)+graph.area[f]*.5);
  if(locks.has(id)||mask[f]||priorPaint[f])locked.add(id)
 }
 let small=0;
 for(const id of counts.keys())if(source(id))small++;
 for(let f=0;f<n;f++){
  const a=labels[f];if(!source(a)||locked.has(a))continue;
  for(let k=0;k<3;k++){
   const g=graph.adj[3*f+k];if(g<0)continue;
   const b=labels[g];if(parents.get(a)!==parents.get(b)||!target(b)||locked.has(b))continue;
   const i=9*f+3*k,j=9*f+3*((k+1)%3);
   const len=Math.hypot(verts[i]-verts[j],verts[i+1]-verts[j+1],verts[i+2]-verts[j+2]);
   if(!len)continue;
   if(!edges.has(a))edges.set(a,new Map());
   const map=edges.get(a);map.set(b,(map.get(b)||0)+len)
  }
 }
 for(const [a,map] of edges){
  let best=0;for(const [b,len] of map)if(len>best){best=len;proposals.set(a,b)}
 }
 $('counts').textContent=proposals.size.toLocaleString()+' eligible of '+small.toLocaleString()+' small groups';
 $('autoMerge').disabled=$('review').disabled=!proposals.size;
}
function mergeSmall(all){
 const plan=all?new Map(proposals):new Map([...proposals].filter(([id])=>selected.has(id)));
 if(!plan.size)return;
 save();
 for(let i=0;i<n;i++)labels[i]=plan.get(labels[i])??labels[i];
 pruneTree();
 selected.clear();$('highlight').checked=false;mode(false);
 status('Merged '+plan.size+' small groups. Undo restores the previous boundaries.')
}
function refreshRule(){
 const rule=$('criterion').value;
 $('areaRow').hidden=rule==='faces';$('faceRow').hidden=rule==='area';
 $('ruleHint').textContent=rule==='both'?'Source must meet both limits. Target must exceed both.':rule==='area'?'Total 3D surface area at the current model scale.':'';
 $('maxFaces').value=faceLimit();$('maxArea').value=areaLimit();
 if(n){suggest();update()}
}
$('maxFaces').onchange=$('maxArea').onchange=$('criterion').onchange=refreshRule;
$('highlight').onchange=()=>{paintView=false;update()};
$('review').onclick=()=>{
 const ids=[...proposals.keys()];if(!ids.length)return;
 inspectId=ids[(ids.indexOf(inspectId)+1)%ids.length];selected=new Set([inspectId]);
 paintView=false;$('highlight').checked=true;mode(false);
 // Face the representative triangle and center it for review.
 const f=labels.indexOf(inspectId),j=f*9;
 const ux=verts[j+3]-verts[j],uy=verts[j+4]-verts[j+1],uz=verts[j+5]-verts[j+2],
       vx=verts[j+6]-verts[j],vy=verts[j+7]-verts[j+1],vz=verts[j+8]-verts[j+2],
       nx=uy*vz-uz*vy,ny=uz*vx-ux*vz,nz=ux*vy-uy*vx;
 yaw=Math.atan2(-nx,-ny);pitch=Math.atan2(nz,Math.hypot(nx,ny));
 zoom=Math.min(15,Math.max(1,size/(8*Math.max(.0001,Math.hypot(ux,uy,uz),Math.hypot(vx,vy,vz)))));
 const x=centers[3*f]-origin[0],y=centers[3*f+1]-origin[1],z=centers[3*f+2]-origin[2];
 const k=.76*zoom*Math.min(W,H)/size;
 panX=-k*(Math.cos(yaw)*x-Math.sin(yaw)*y);
 panY=k*(Math.cos(pitch)*z+Math.sin(pitch)*(Math.sin(yaw)*x+Math.cos(yaw)*y));
 render();
 if(!hit.some(v=>v>=0&&labels[v]===inspectId))status('This group is occluded. Rotate to inspect it or choose Next.',true)
};
$('autoMerge').onclick=()=>mergeSmall(true);
$('mergePicked').onclick=()=>mergeSmall(false);

function draw(){
 if(!n||!pixels)return;
 const highlight=$('highlight').checked&&!paintView,targets=new Set();
 if(highlight)for(const id of selected)if(proposals.has(id))targets.add(proposals.get(id));
 const data=pixels.data,sel=new Uint8Array(n),rgb=new Uint32Array(n);
 for(let i=0;i<n;i++){
  sel[i]=selected.has(labels[i]);
  rgb[i]=highlight?(targets.has(labels[i])?0x59ffca:proposals.has(labels[i])?0xff6985:0x717e92):paintView?(colors[mask[i]]??0x959fac):palette[guide.get(labels[i])??0]
 }
 for(let p=0;p<hit.length;p++){
  let i=hit[p],j=4*p;if(i<0){data[j+3]=0;continue}
  let edge=(p>=W&&hit[p-W]>=0&&labels[hit[p-W]]!==labels[i])||(p%W&&hit[p-1]>=0&&labels[hit[p-1]]!==labels[i]);
  let c=rgb[i],k=shade[i]*(edge&&!paintView ? .42 : 1);
  if(sel[i]){c=edge?0xffffff:0xffe269;k=edge?1:shade[i]}
  if(!sel[i]&&locks.has(labels[i])&&edge)c=0xeeeeff,k=1;
  data[j]=(c>>16)*k;data[j+1]=(c>>8&255)*k;data[j+2]=(c&255)*k;data[j+3]=255
 }
 ctx.putImageData(pixels,0,0);
 if(first>=0){
  let j=first*9;ctx.beginPath();ctx.arc((proj[j]+proj[j+3]+proj[j+6])/3,(proj[j+1]+proj[j+4]+proj[j+7])/3,6,0,2*Math.PI);ctx.fillStyle='white';ctx.fill();ctx.stroke()
 }
}
function update(){
 if(lastLabels!==labels){lastLabels=labels;
 guide.clear();
 const neighbors=new Map();
 for(let e=0;e<3*n;e++){
  let j=graph.adj[e];if(j<0)continue;
  let a=labels[Math.floor(e/3)],b=labels[j];if(a===b)continue;
  if(!neighbors.has(a))neighbors.set(a,new Set());neighbors.get(a).add(b)
 }
 for(let id of new Set(labels)){
  let used=new Set();for(let other of neighbors.get(id)||[])used.add(guide.get(other));
  let c=(id*7)%palette.length;for(let k=0;k<palette.length&&used.has(c);k++)c=(c+1)%palette.length;
  guide.set(id,c)
 }
 groupCount=guide.size;suggest();}
 $('mergePicked').disabled=![...selected].some(id=>proposals.has(id));
 let painted=0,marked=0,selectedArea=0;for(let i=0;i<n;i++){if(mask[i])painted++;if(selected.has(labels[i])){marked++;selectedArea+=graph.area[i]*.5}}
 $('stat').textContent=n.toLocaleString()+' faces  ·  '+groupCount.toLocaleString()+(groupCount===1?' group  ·  ':' groups  ·  ')+(100*painted/n).toFixed(1)+'% assigned';
 $('summary').textContent=selected.size+' selected · '+marked.toLocaleString()+(marked===1?' face':' faces')+(marked?' · '+formatArea(selectedArea)+' mm²':'');
 $('merge').disabled=selected.size<2;$('undo').disabled=!historyStack.length;$('apply').disabled=!n||busy;
 $('apply').textContent=painted?'Save painted 3MF + groups…':'Save 3MF with groups…';
 $('erase').disabled=!marked;$('clear').disabled=!marked;
 $('colors').classList.toggle('on',paintView);$('groups').classList.toggle('on',!paintView);
 $('split').classList.toggle('on',split);$('pick').classList.toggle('on',!split);
 $('tip').textContent=split?(first<0?'Click the first feature to keep together.':'Click a different feature in this group. Esc cancels.'):'Click to select a group · Shift-click to add or remove groups.';
 treeControls();draw()
}
// A leaf owns faces. Internal IDs remain reserved until collapse.
let parents=new Map(),locks=new Set(),nextId=1;
function resetTree(){
 parents.clear();locks.clear();nextId=1;
 for(const v of labels)nextId=Math.max(nextId,v+1)
}
function newLeaf(parent){
 const id=nextId++;parents.set(id,parent);return id
}
function depthOf(id){
 let d=0;while(parents.has(id)){id=parents.get(id);d++}return d
}
function containsGroup(root,id){
 while(id!==root&&parents.has(id))id=parents.get(id);
 return id===root
}
function anyLocked(){for(const id of selected)if(locks.has(id))return true;return false}
function siblings(){
 let p=parents.get(selected.values().next().value);
 for(const id of selected)if(parents.get(id)!==p)return false;
 return true
}
function collapseTarget(){
 if(!selected.size||!siblings())return;
 const root=parents.get(selected.values().next().value);
 if(!root)return;
 for(const id of locks)if(containsGroup(root,id))return;
 return root
}
function pruneTree(){
 const keep=new Map();
 for(let id of new Set(labels)){
  while(parents.has(id)&&!keep.has(id)){
   keep.set(id,parents.get(id));id=parents.get(id)
  }
 }
 parents=keep
}
function collapse(){
 const root=collapseTarget();if(!root)return;
 const children=new Set();
 for(const id of guide.keys())if(containsGroup(root,id))children.add(id);
 save();for(let i=0;i<n;i++)if(children.has(labels[i]))labels[i]=root;
 pruneTree();selected=new Set([root]);mode(false);
 status('Restored parent group. Face colors were kept.')
}
// Build a compact induced graph. Exterior faces never participate in growth.
function localParts(faces,index,level){
 const count=faces.length,adj=new Int32Array(3*count).fill(-1),area=new Float32Array(count),
 strength=new Float32Array(3*count),dist=new Float32Array(3*count);
 let total=0;
 for(let i=0;i<count;i++)index[faces[i]]=i;
 for(let i=0;i<count;i++){
  const f=faces[i];total+=area[i]=graph.area[f];
  for(let k=0;k<3;k++){
   let e=3*f+k,g=graph.adj[e],j=3*i+k;
   if(g>=0)adj[j]=index[g];
   strength[j]=graph.strength[e];dist[j]=graph.dist[e]
  }
 }
 for(const f of faces)index[f]=-1;
 const local={adj,area,total,strength,dist};
 const detail=Math.min(100,level+Math.min(15,3*Math.log2(Math.max(1,graph.total/Math.max(total,1e-12)))));
 let pieces=segment(detail,local);
 if(pieces.some(v=>v!==pieces[0]))return [pieces,false];
 // Smooth patch: two distant seeds and curvature-weighted surface distances.
 function far(from){
  let best=-1,at=from;
  const a=3*faces[from];
  for(let i=0;i<count;i++)if(i!==from){
   const b=3*faces[i],d=(centers[a]-centers[b])**2+(centers[a+1]-centers[b+1])**2+(centers[a+2]-centers[b+2])**2;
   if(d>best){best=d;at=i}
  }
  return at
 }
 const a=far(0),b=far(a);pieces.fill(0);pieces[a]=1;pieces[b]=2;grow(pieces,null,local);
 return [pieces,true]
}
function subdivide(){
 if(!selected.size||anyLocked())return;
 const batches=new Map(),index=new Int32Array(n).fill(-1);
 for(let i=0;i<n;i++)if(selected.has(labels[i])){
  if(!batches.has(labels[i]))batches.set(labels[i],[]);
  batches.get(labels[i]).push(i)
 }
 let changed=0,fallback=0,children=0;
 for(const [parent,faces] of batches){
  if(faces.length<2)continue;
  const [pieces,smooth]=localParts(faces,index,+$('detail').value);
  if(!changed)save();
  changed++;if(smooth)fallback++;
  const ids=new Map();
  for(let j=0;j<faces.length;j++){
   const v=pieces[j];if(!ids.has(v))ids.set(v,newLeaf(parent));
   labels[faces[j]]=ids.get(v)
  }
  children+=ids.size
 }
 if(!changed)return status('Each selected group already contains a single face.');
 selected.clear();paintView=false;$('highlight').checked=false;mode(false);
 status(changed+' groups → '+children+' children. '+(fallback?fallback+' smooth regions split using distant seeds. ':'')+'Pick a child to refine or collapse.')
}
function treeControls(){
 const blocked=anyLocked(),single=selected.size===1?selected.values().next().value:0;
 $('subdivide').disabled=!selected.size||blocked;
 $('collapse').disabled=!collapseTarget();
 $('lock').disabled=!selected.size;$('lock').textContent=blocked?'Unlock selected':'Lock selected';
 $('run').disabled=!!locks.size;
 $('hierarchy').textContent=(single?'Group '+single+' · Level '+depthOf(single)+(parents.has(single)?' · Parent '+parents.get(single):'')+' · ':'')+locks.size+' locked'+(blocked?' · Selection protected':'');
 $('merge').disabled=blocked||selected.size<2||!siblings();
 if(blocked)$('erase').disabled=true;
}
$('subdivide').onclick=subdivide;
$('collapse').onclick=collapse;
$('lock').onclick=()=>{
 if(!selected.size)return;
 const unlock=anyLocked();save();
 for(const id of selected)if(unlock)locks.delete(id);else locks.add(id);
 mode(false)
};
function treeData(){
 const values=new Uint32Array(2*(parents.size+locks.size));let j=0;
 for(const [child,parent] of parents){values[j++]=child;values[j++]=parent}
 for(const id of locks){values[j++]=0;values[j++]=id}
 return encode(new Uint8Array(values.buffer))
}
function loadTree(raw){
 resetTree();
 const pairs=new Uint32Array(raw.slice(5*n).buffer);
 for(let i=0;i<pairs.length;i+=2){
  const child=pairs[i],p=pairs[i+1];
  if(!child)locks.add(p);else if(p>0&&p<child)parents.set(child,p)
 }
}

let modelKey='',draftTimer=0,serial=0;
function groupData(){return {tree:treeData(),labels:encode(new Uint8Array(labels.buffer,labels.byteOffset,labels.byteLength)),mask:encode(mask)}}
function scheduleDraft(){
 if(!modelKey)return;
 const ticket=++serial;
 clearTimeout(draftTimer);
 $('draftInfo').textContent='Saving groups…';
 draftTimer=setTimeout(()=>{
  if(ticket!==serial||!n)return;
  orca.postMessage({action:'draft',object:Number(current),key:modelKey,serial:ticket,...groupData()})
 },550)
}
function save(){
 scheduleDraft();
 lastLabels=null;
 dirty=true;historyStack.push([labels.slice(),mask.slice(),new Set(selected),paintView,new Map(parents),new Set(locks),nextId]);
 if(historyStack.length>Math.min(10,Math.max(2,Math.floor(26000000/n))))historyStack.shift()
}
function mode(on){split=on;first=-1;status();update()}
function choose(i,more){
 if(i<0)return;
 status();
 let id=labels[i];
 if(split){
  if(locks.has(id))return status("Unlock this group before splitting.",true);
  if(first<0){first=i;selected=new Set([id]);update();return}
  if(labels[first]!==id||i===first)return status('Choose another face in the highlighted group.',true);
  let parts=new Uint32Array(n);parts[first]=1;parts[i]=2;grow(parts,g=>labels[g]===id);
  save();const left=newLeaf(id),right=newLeaf(id);
  for(let j=0;j<n;j++)if(labels[j]===id)labels[j]=parts[j]===2?right:left;
  selected=new Set([right]);mode(false);return
 }
 if(!more)selected.clear();
 if(more&&selected.has(id))selected.delete(id);else selected.add(id);
 update()
}
function assign(slot){
 if(anyLocked())return status('Unlock selected groups before painting.',true);
 if(!selected.size)return status('Select a group on the model first.',true);
 save();for(let i=0;i<n;i++)if(selected.has(labels[i]))mask[i]=slot;
 selected.clear();$('highlight').checked=false;paintView=true;mode(false)
}
$('merge').onclick=()=>{
 if(selected.size<2||anyLocked()||!siblings())return;save();let id=selected.values().next().value;
 for(let i=0;i<n;i++)if(selected.has(labels[i]))labels[i]=id;
 pruneTree();selected=new Set([id]);mode(false)
};
$('undo').onclick=()=>{if(historyStack.length){dirty=true;scheduleDraft();[labels,mask,selected,paintView,parents,locks,nextId]=historyStack.pop();lastLabels=null;mode(false)}};
$('erase').onclick=()=>assign(0);$('clear').onclick=()=>{selected.clear();mode(false)};
$('split').onclick=()=>mode(true);$('pick').onclick=()=>mode(false);
$('colors').onclick=()=>{$('highlight').checked=false;paintView=true;update()};$('groups').onclick=()=>{paintView=false;update()};
$('detail').oninput=()=>$('level').value=$('detail').value;
$('run').onclick=()=>{if(locks.size)return;save();labels=segment(+$('detail').value);resetTree();selected.clear();paintView=false;mode(false)};
// Shared Prism navigation. Keep camera gestures separate from editing tools.
let panX=0,panY=0;
function resetCamera(front=false){
 if(!n||busy)return;
 yaw=front?0:-.32;pitch=front?0:.22;panX=panY=0;zoom=1;
 if(restoreTimer)finishMotion();else render()
}
function beginCamera(e){
 return {id:e.pointerId,cx:e.clientX,cy:e.clientY,pan:e.button!==0,moved:false}
}
function moveCamera(e,state){
 const dx=e.clientX-state.cx,dy=e.clientY-state.cy;
 if(!state.moved&&Math.hypot(dx,dy)<3)return;
 state.moved=true;state.cx=e.clientX;state.cy=e.clientY;
 if(state.pan){
  const box=cv.getBoundingClientRect();
  panX+=dx*W/box.width;panY+=dy*H/box.height
 }else{
  yaw+=dx*.009;pitch=Math.max(-Math.PI,Math.min(Math.PI,pitch+dy*.009))
 }
 previewMotion()
}
function zoomBy(scale){
 if(!n||busy)return;
 zoom=Math.min(15,Math.max(.3,zoom*scale));previewMotion();
 if(n>500000){clearTimeout(restoreTimer);restoreTimer=setTimeout(finishMotion,160)}
}
cv.oncontextmenu=e=>e.preventDefault();
cv.onwheel=e=>{
 e.preventDefault();
 const unit=e.deltaMode===1?16:e.deltaMode===2?cv.clientHeight:1;
 zoomBy(Math.exp(-e.deltaY*unit*.001))
};
cv.tabIndex=0;cv.setAttribute('aria-label','3D model');
const viewFront=$('front'),view3D=$('home');
viewFront.onclick=()=>resetCamera(true);view3D.onclick=()=>resetCamera();
const modKey=/Mac/i.test(navigator.platform)?'⌘':'Ctrl+';
$('keyUndo').textContent=modKey+'Z';$('keySave').textContent=modKey+'S';
for(const [el,description,key] of [[viewFront,'Front view','F'],[view3D,'Reset 3D view','Home'],[$('undo'),'Undo',modKey+'Z'],[$('apply'),'Save 3MF as…',modKey+'S']]){
 el.title=description+' ('+key+')';
 el.setAttribute('aria-keyshortcuts',key.replace('Ctrl+','Control+').replace('⌘','Meta+'))
}
window.addEventListener('keydown',e=>{
 if(e.defaultPrevented||e.isComposing||e.altKey||(e.shiftKey&&e.code!=="Equal")||busy||!n||drag||
    $('saveAs').open||e.target.closest?.('input:not([type=range]):not([type=checkbox]),textarea,select,[contenteditable]'))return;
 let run;
 if(e.ctrlKey||e.metaKey){
  if(e.code==='KeyZ')run=()=>$('undo').click();
  if(e.code==='KeyS')run=()=>$('apply').click()
 }else{
  if(e.code==='Home')run=()=>view3D.click();
  if(e.code==='KeyF')run=()=>viewFront.click();
  if(e.code==='Escape')run=()=>{mode(false)};
  if(e.code==='Equal'||e.code==='NumpadAdd')run=()=>zoomBy(1.2);
  if(e.code==='Minus'||e.code==='NumpadSubtract')run=()=>zoomBy(1/1.2)
 }
 if(!run)return;
 e.preventDefault();e.stopPropagation();
 if(!e.repeat||/^(Equal|Minus|NumpadAdd|NumpadSubtract)$/.test(e.code))run()
},true);

cv.onpointerdown=e=>{
 if(!n||busy||drag||e.button>2||!e.isPrimary)return;
 if(restoreTimer)finishMotion();
 e.preventDefault();cv.focus({preventScroll:true});cv.setPointerCapture(e.pointerId);
 drag=beginCamera(e)
};
cv.onpointermove=e=>{if(drag?.id===e.pointerId)moveCamera(e,drag)};
cv.onpointerup=e=>{
 if(drag?.id!==e.pointerId)return;
 if(!drag.pan&&!drag.moved){let [x,y]=coords(e);choose(hit[Math.floor(y)*W+Math.floor(x)]??-1,e.shiftKey)}
 if(drag.moved)finishMotion();drag=null
};
cv.onpointercancel=cv.onlostpointercapture=e=>{
 if(drag?.id!==e.pointerId)return;
 if(drag.moved)finishMotion();drag=null
};
$('stash').onclick=()=>send('save',groupData());
$('restore').onclick=()=>send('restore');
$('apply').onclick=openSave;
function exportCopy(dest){send('apply',{...groupData(),...dest})}
function discard(){return !dirty||confirm('Discard this session’s face groups and assignments?')}
$('refresh').onclick=()=>{if(discard())send('list')};
$('object').onchange=()=>{if(discard())send('mesh');else $('object').value=current};
let saveTicket=0, saveOptions=null, saveParent='', saveAttempt=false;
function requestFolder(action,folder){
 $('directories').replaceChildren();$('upFolder').disabled=true;
 $('saveNote').textContent='Loading…';
 orca.postMessage({action,folder,ticket:++saveTicket})
}
function browseFolder(folder){
 $('saveFolder').value=folder;
 requestFolder('browseFolder',folder)
}
function openSave(){
 if(busy||$('saveAs').open)return;
 saveOptions=null;$('saveName').value=$('saveFolder').value='';
 $('confirmSave').disabled=true;$('saveAs').showModal();requestFolder('saveOptions','')
}
function folderReply(m){
 if(m.browser!==saveTicket||!$('saveAs').open)return;
 if(m.problem){$('saveNote').textContent=m.problem;return}
 $('saveFolder').value=m.folder;
 $('saveNote').textContent='Existing files are protected. The .3mf extension is added automatically.';
 if(m.filename){
  saveOptions=m;$('confirmSave').disabled=false;
  $('projectFolder').textContent=m.folder===m.home?'Default folder':'Project folder';
  $('saveName').value=m.filename;$('saveName').focus();$('saveName').setSelectionRange(0,m.filename.length-4);
  return
 }
 saveParent=m.up;$('upFolder').disabled=m.up===m.folder;
 const separator=m.folder.startsWith('/')?'/':'\\';
 for(const name of m.folders){
  const btn=document.createElement('button');btn.textContent='▸  '+name;
  btn.onclick=()=>browseFolder(m.folder+(m.folder.endsWith(separator)?'':separator)+name);
  $('directories').append(btn)
 }
 if(!m.folders.length)$('saveNote').textContent='No subfolders. You can save here.'
}
$('saveFolder').oninput=()=>{saveTicket++;$('directories').replaceChildren();$('upFolder').disabled=true;$('saveNote').textContent=''};
$('saveFolder').onkeydown=e=>{if(e.key==='Enter')$('browseFolder').click()};
$('browseFolder').onclick=()=>browseFolder($('saveFolder').value);
$('upFolder').onclick=()=>browseFolder(saveParent);
for(const [id,key] of [['homeFolder','home'],['projectFolder','folder'],['storageFolder','storage']]){
 $(id).onclick=()=>{if(saveOptions)browseFolder(saveOptions[key])}
}
$('cancelSave').onclick=()=>$('saveAs').close();
$('saveName').onkeydown=e=>{if(e.key==='Enter')$('confirmSave').click()};
$('confirmSave').onclick=()=>{
 if(busy||!saveOptions)return;
 const folder=$('saveFolder').value,filename=$('saveName').value.trim();
 if(!folder||!filename){$('saveNote').textContent='Choose a folder and enter a file name.';return}
 $('saveAs').close();saveAttempt=true;exportCopy({folder,filename})
};
function handleSaveReply(m){
 if(m.browser!==undefined){folderReply(m);return true}
 if(saveAttempt&&m.draft===undefined&&(m.error||m.ok)){
  saveAttempt=false;
  if(m.error){$('saveNote').textContent=m.error;$('saveAs').showModal();$('saveName').focus()}
 }
 return false
}

function receive(m){
 if(m.duplicate)return;
 if(handleSaveReply(m))return;
 if(m.draft===undefined){
  if(m.progress||m.streamed||stopped){
   try{return consume(m)}catch(e){orca.postMessage({action:'cancel'});return stopLoad(e.message)}
  }
  $('loading').hidden=true;batch=null
 }
 if(m.draft!==undefined){
  if(m.key===modelKey&&m.draft===serial){
   $('draftInfo').textContent=m.error?'Autosave failed. Use Save local checkpoint.':'Groups autosaved locally';
   if(!m.error)dirty=false
  }
  return
 }
 clearInterval(retry);
 busy=false;$('object').disabled=$('refresh').disabled=false;$('busy').textContent='';
 const layout=document.querySelector('.layout');
 if(m.error){status(m.error,true);if(current)$('object').value=current;layout.inert=!n;if(n)update();return}
 if(m.project){
  clearTimeout(draftTimer);serial++;modelKey='';
  project=m.project;n=0;dirty=false;current='';
  $('object').replaceChildren(...project.objects.map(o=>new Option(o.name,o.id)));
  $('swatches').replaceChildren();colors=[];
  for(let f of project.spools){
   let b=document.createElement('button');b.className='chip';b.title=f.name+' '+f.color;
   let dot=document.createElement('span');dot.className='dot';dot.style.background=f.color;dot.textContent=f.id;
   b.append(dot,document.createTextNode(f.material));b.onclick=()=>assign(f.id);$('swatches').append(b);
   colors[f.id]=parseInt(f.color.slice(1),16)
  }
  $('height').textContent=project.height+' mm';send('mesh');return
 }
 if(m.mesh){
  clearTimeout(draftTimer);serial++;modelKey=m.key||'';$('draftInfo').textContent='';
  current=String(m.object);
  $('object').value=current;
  if(m.prepared){
   $('highlight').checked=false;mask=new Uint8Array(n);historyStack=[];dirty=false;selected.clear();paintView=false;split=false;first=-1;
   if(m.saved)labels=new Uint32Array(n);resetTree()
  }else{
  verts=unpack(m.mesh,Float32Array);n=m.count;
  priorPaint=m.prior?unpack(m.prior,Uint8Array):new Uint8Array(n);
  $('highlight').checked=false;mask=new Uint8Array(n);historyStack=[];dirty=false;selected.clear();paintView=false;split=false;first=-1;
  centers=new Float32Array(n*3);proj=new Float32Array(verts.length);
  let lo=[Infinity,Infinity,Infinity],hi=lo.map(x=>-x);
  for(let i=0;i<verts.length;i++){let j=i%3;lo[j]=Math.min(lo[j],verts[i]);hi[j]=Math.max(hi[j],verts[i])}
  origin=lo.map((v,i)=>(v+hi[i])/2);size=Math.max(.0001,...hi.map((v,i)=>v-lo[i]));
  for(let i=0;i<n;i++)for(let j=0;j<3;j++)centers[3*i+j]=(verts[9*i+j]+verts[9*i+3+j]+verts[9*i+6+j])/3;
  graph=surface(unpack(m.topology,Uint32Array));labels=segment(+$('detail').value);resetTree();
  }
  yaw=-.32;pitch=.22;panX=panY=0;zoom=1;resize()
 }
 if(m.saved){
  if(!m.mesh)save();let raw=unpack(m.saved,Uint8Array);
  labels=new Uint32Array(raw.buffer,0,n).slice();mask=raw.slice(4*n,5*n);loadTree(raw);selected.clear();paintView=false;mode(false);status(m.note||'Restored saved groups.')
 }
 if(m.warning)status(m.warning,true);
 if(m.ok){status(m.ok);if(m.checkpoint)dirty=false}
 layout.inert=false;update()
}
new ResizeObserver(resize).observe($('scene'));
document.querySelector('.layout').inert=true;
let tries=0;
const retry=setInterval(()=>{if(project||++tries>24){clearInterval(retry);return}if(window.orca&&busy&&listRequest)orca.postMessage({action:'list',request:listRequest})},1500);
function connect(){if(window.orca){orca.onMessage(receive);send('list')}else if(++tries<80)setTimeout(connect,150);else status('Reload Prism Groups in OrcaSlicer.',true)}
connect();
</script></html>

'''
try:
    import orca
except ImportError:
    orca=None

if orca is not None:
    class GroupsPage(orca.pages.PagesPluginCapabilityBase):
        def get_name(self):return 'Prism Groups'
        def on_load(self):self.studio=Studio(orca.host.plugin.storage())
        def get_ui(self):return PAGE
        def on_message(self,message):self.post_message(self.studio.handle(message))

    @orca.plugin
    class PrismGroups(orca.base):
        def register_capabilities(self):orca.register_capability(GroupsPage)
