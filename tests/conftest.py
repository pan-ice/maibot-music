"""以包形式加载单独检出的音乐插件。"""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import sys

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_PACKAGE_NAME = "maibot_music_test_target"
_SPEC = spec_from_file_location(
    _PACKAGE_NAME, _PLUGIN_ROOT / "__init__.py", submodule_search_locations=[str(_PLUGIN_ROOT)],
)
assert _SPEC is not None and _SPEC.loader is not None
_PACKAGE = module_from_spec(_SPEC)
sys.modules[_PACKAGE_NAME] = _PACKAGE
_SPEC.loader.exec_module(_PACKAGE)
