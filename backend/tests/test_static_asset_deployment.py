"""Tabs opened before a deploy must still load their old lazy page chunks."""
import importlib.util,json
from pathlib import Path
spec=importlib.util.spec_from_file_location('prepare_local_stack',Path(__file__).resolve().parents[2]/'scripts/prepare-local-stack.py')
prepare=importlib.util.module_from_spec(spec);spec.loader.exec_module(prepare)

def test_keeps_previous_but_not_unbounded_generations(tmp_path):
    builds=[]
    for name in ('old','current','next'):
        root=tmp_path/name;(root/'assets').mkdir(parents=True)
        (root/'assets'/f'{name}.js').write_text(name)
        builds.append(root)
    prepare.preserve_previous_assets(builds[1],builds[0])
    assert (builds[1]/'assets/old.js').read_text()=='old'
    prepare.preserve_previous_assets(builds[2],builds[1])
    assert (builds[2]/'assets/current.js').read_text()=='current'
    assert not (builds[2]/'assets/old.js').exists()
    assert json.loads((builds[2]/'asset-generations.json').read_text())==[['assets/next.js'],['assets/current.js']]

def test_manifest_cannot_copy_outside_asset_directory(tmp_path):
    target=tmp_path/'target';staging=tmp_path/'new';target.mkdir();staging.mkdir()
    (tmp_path/'private.txt').write_text('sentinel')
    (target/'asset-generations.json').write_text(json.dumps([['../private.txt','/private.txt']]))
    prepare.preserve_previous_assets(staging,target)
    assert not (staging/'private.txt').exists()
