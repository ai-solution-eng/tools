"""seaweedfs_mcp — MCP 2.0 server for a SeaweedFS S3-compatible object store.

The product contract: an agent can pull object data to its OWN local disk
without ever pulling bytes through its context window. Tool results carry
metadata and bounded, explicitly-truncated text only; binary content is
reachable exclusively via ``presign_get`` URLs the caller downloads itself.
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
