"""Check shared Prism engine functions without executing either plugin."""
import argparse
import ast
import hashlib
from pathlib import Path

NAMES = """enabled metadata transform save_destination save_browser write_copy point component_path component_refs scoped_key save_mesh_edits parts
triangle_indices vertices_of code snapshot mesh_stamp error_message mac_available_memory
memory_budget inflate rewrite_faces""".split()
ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT / ('prism_groups.py' if (ROOT/'prism_groups.py').exists() else 'prism_paint_any.py')

def core(path):
    source = path.read_text(encoding='utf8')
    tree = ast.parse(source)
    found = {node.name:ast.get_source_segment(source,node)
             for node in tree.body if isinstance(node,ast.FunctionDef) and node.name in NAMES}
    if set(found)!=set(NAMES):
        raise ValueError('Missing core functions: '+str(set(NAMES)-found.keys()))
    return found

def digest(parts):
    return hashlib.sha256('\n'.join(parts[key] for key in NAMES).encode()).hexdigest()

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('other',nargs='?',type=Path,help='Sibling plugin to compare')
    args=parser.parse_args()
    local=core(LOCAL)
    if args.other:
        other=core(args.other)
        changed=[k for k in NAMES if local[k]!=other[k]]
        if changed:
            raise SystemExit('Shared functions differ: '+', '.join(changed))
    checksum=digest(local)
    if checksum!=(ROOT/'tests/core.sha256').read_text().strip():
        raise SystemExit('Review the same change in both plugins before updating tests/core.sha256 to '+checksum)
    print('Shared Prism engine OK',checksum)
