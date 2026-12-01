import os
import importlib.util
import sys

# Ensure the module can be imported without side effects
spec = importlib.util.spec_from_file_location(
    "rustchain_universal_miner",
    os.path.join(os.path.dirname(__file__), "rustchain_universal_miner.py")
)
module = importlib.util.module_from_spec(spec)
sys.modules["rustchain_universal_miner"] = module
spec.loader.exec_module(module)

def test_default_node_url():
    """
    Verify that the default NODE_URL uses HTTPS and does not include a port,
    matching the actual RustChain node endpoint.
    """
    # Ensure the environment variable is not set for this test
    if "RUSTCHAIN_NODE" in os.environ:
        del os.environ["RUSTCHAIN_NODE"]
    # Reload the module to pick up the default
    import importlib
    importlib.reload(module)

    assert module.NODE_URL == "https://50.28.86.131", \
        f"Expected default NODE_URL to be https://50.28.86.131, got {module.NODE_URL}"