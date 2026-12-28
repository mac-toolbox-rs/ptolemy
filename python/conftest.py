"""Runs the tests here without installing the library."""
import importlib.metadata, pathlib, sys
try: importlib.metadata.distribution('ptolemy')
except importlib.metadata.PackageNotFoundError:
    sys.path.insert(0, str(pathlib.Path(__file__).parent))
    pytest_plugins = ['ptolemy.pytest_plugin']
